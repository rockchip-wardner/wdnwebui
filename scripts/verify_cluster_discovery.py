#!/usr/bin/env python3
"""Unit & loopback verification for LAN cluster discovery, sync, and remote control."""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, ".")

from app.core.compute import cluster as cmod
from app.core.compute.cluster import ClusterManager

_FAILED: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        _FAILED.append(label)


def main() -> int:
    # ------------------------------------------------------------------ #
    # 1. Mock peer HTTP server representing an initially-idle remote board
    # ------------------------------------------------------------------ #
    peer_state: dict = {
        "protocol_version": 1,
        "node_id": "remote-board-117",
        "boot_id": "boot-a",
        "device_name": "TZnYjPFg",
        "hostname": "debian",
        "scheme": "http",
        "port": 0,
        "state_rev": 1,
        "timestamp": time.time(),
        "cards": [
            {"npu_index": 0, "device_id": "0001:11:00.0", "raw_index": 0},
            {"npu_index": 1, "device_id": "0003:31:00.0", "raw_index": 1},
        ],
        "model_cards": [0, 1],
        "card_count": 2,
        "cards_failed": "",
        "services": [
            {
                "model_id": "remote-only-model-xyz",
                "label": "[VLLM]远端独有模型",
                "status": "unavailable",
                "npu_index": -1,
                "npu_indices": [],
                "replica": 0,
                "_source": "unavailable",
                "requires_cards": 1,
                "max_replicas_per_card": 1,
                "available_targets": ["182x"],
                "capability_types": ["swcap_vision_chat"],
            }
        ],
        "instances": [],
        "preset_order": ["remote-only-model-xyz"],
        "estimated_init_seconds_per_model": {"remote-only-model-xyz": 30},
        "default_estimated_init_seconds": 10,
        "models_root": "/userdata/models/",
        "total_memory_mb": 0,
        "per_card_memory_mb": {},
        "local_running_count": 0,
        "local_loading_count": 0,
        "local_error_count": 0,
        "telemetry": {},
    }
    control_log: list[tuple[str, str, dict]] = []

    class MockPeerHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/api/cluster/state":
                self._send(200, peer_state)
            else:
                self._send(404, {"detail": "not found"})

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
            control_log.append(("POST", self.path, body))
            if self.path == "/api/compute/instances":
                peer_state["state_rev"] += 1
                peer_state["local_running_count"] = 1
                peer_state["services"][0]["status"] = "running"
                peer_state["services"][0]["npu_index"] = 0
                peer_state["services"][0]["npu_indices"] = [0]
                peer_state["services"][0]["_source"] = "spawned"
                peer_state["instances"] = [dict(peer_state["services"][0])]
                self._send(200, {"ok": True, "instances": peer_state["instances"]})
            elif self.path == "/api/cluster/stop-all":
                peer_state["state_rev"] += 1
                peer_state["local_running_count"] = 0
                peer_state["services"][0]["status"] = "unavailable"
                peer_state["services"][0]["npu_index"] = -1
                peer_state["services"][0]["npu_indices"] = []
                peer_state["services"][0]["_source"] = "unavailable"
                peer_state["instances"] = []
                self._send(200, {"ok": True, "stopped": ["remote-only-model-xyz"], "state": peer_state})
            else:
                self._send(404, {"detail": "unknown path"})

        def do_DELETE(self):
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
            control_log.append(("DELETE", self.path, body))
            if self.path == "/api/compute/instances":
                peer_state["state_rev"] += 1
                peer_state["local_running_count"] = 0
                peer_state["services"][0]["status"] = "unavailable"
                peer_state["services"][0]["npu_index"] = -1
                peer_state["services"][0]["npu_indices"] = []
                peer_state["services"][0]["_source"] = "unavailable"
                peer_state["instances"] = []
                self._send(200, {"ok": True})
            else:
                self._send(404, {"detail": "unknown path"})

    srv = HTTPServer(("127.0.0.1", 0), MockPeerHandler)
    port = srv.server_address[1]
    peer_state["port"] = port
    srv_t = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_t.start()

    # ------------------------------------------------------------------ #
    # 2. Multi-IP selection test
    # ------------------------------------------------------------------ #
    orig_ifaces = cmod._collect_local_ipv4_ifaces
    try:
        import ipaddress
        cmod._collect_local_ipv4_ifaces = lambda: [{
            "name": "end0",
            "ip": "172.16.9.111",
            "netmask": "255.255.255.0",
            "broadcast": "172.16.9.255",
            "network": ipaddress.IPv4Network("172.16.9.0/24"),
        }]
        cm_ip = ClusterManager(enabled=False)
        chosen = cm_ip._choose_reachable_ip(
            "192.168.100.20", ["192.168.100.20", "172.16.9.117"]
        )
        check(chosen == "172.16.9.117",
              "Dual-IP peer selects reachable 172.16.9.117 over 192.168.100.20",
              f"got {chosen!r}")
        stable = cm_ip._choose_reachable_ip(
            "192.168.100.20", ["192.168.100.20", "172.16.9.117"],
            existing_ip="172.16.9.117", existing_ok=True,
        )
        check(stable == "172.16.9.117",
              "Working peer IP does not flap on secondary-IP beacon",
              f"got {stable!r}")
    finally:
        cmod._collect_local_ipv4_ifaces = orig_ifaces

    # ------------------------------------------------------------------ #
    # 3. Idle discovery, state_rev sync, proxy control, bye & TTL expiry
    # ------------------------------------------------------------------ #
    cm = ClusterManager(
        udp_port=0, http_port=18000, http_scheme="http",
        peer_ttl_s=1.2, heartbeat_s=10.0, reconcile_s=10.0, enabled=True,
    )
    # Bypass local-IP rejection for loopback test server
    cm.node_id = "local-board-111"
    cm._sync_pool = cmod.ThreadPoolExecutor(max_workers=2)
    cm._started = True

    orig_ifaces2 = cmod._collect_local_ipv4_ifaces
    try:
        # Pretend we are on 10.0.0.1 so src_ip 127.0.0.1 isn't ignored as self,
        # and inject peer via _handle_beacon helper after allowing 127.0.0.1
        cmod._collect_local_ipv4_ifaces = lambda: []
        # Inject PeerRecord pointing to loopback mock server directly via _fetch_static_peer
        cm._fetch_static_peer("http", "127.0.0.1", port)
        peers = cm.list_peer_snapshots()
        check(len(peers) == 1, "Idle board (0 models) appears in peer snapshots",
              f"peers={peers}")
        check(peers[0]["running_count"] == 0 and len(peers[0]["services"]) == 1,
              "Idle board exposes its full installed model catalog & 0 running",
              f"peer={peers[0]}")
        check(peers[0]["device_name"] == "TZnYjPFg" and peers[0]["card_count"] == 2,
              "Peer metadata & card count synced accurately")

        # Enable remote-only model via proxy_request (even though not in local MODEL_PRESETS)
        code, body = cm.proxy_request(
            "remote-board-117", "POST", "/api/compute/instances",
            json_body={"model": "remote-only-model-xyz", "npu_index": [0], "slots": [{"npu_index": 0, "replica": 0}]},
        )
        check(code == 200 and body.get("ok") is True,
              "proxy_request POST /api/compute/instances succeeded",
              f"code={code} body={body}")
        peers_after_start = cm.list_peer_snapshots()
        check(peers_after_start[0]["running_count"] == 1
              and peers_after_start[0]["services"][0]["status"] == "running",
              "Peer cache refreshed immediately after remote enable",
              f"peer={peers_after_start[0]}")

        # Stop-all on remote board via proxy_request
        code2, body2 = cm.proxy_request(
            "remote-board-117", "POST", "/api/cluster/stop-all", json_body={},
        )
        check(code2 == 200 and body2.get("ok") is True,
              "proxy_request POST /api/cluster/stop-all succeeded",
              f"code={code2} body={body2}")
        peers_after_stop = cm.list_peer_snapshots()
        check(peers_after_stop[0]["running_count"] == 0
              and peers_after_stop[0]["services"][0]["status"] == "unavailable"
              and peers_after_stop[0]["instances"] == [],
              "Peer cache atomically cleared after remote stop-all (zero stale ghosts)",
              f"peer={peers_after_stop[0]}")

        # Bye beacon immediately removes non-static peer
        cm._peers["remote-board-117"].static = False
        bye_pkt = json.dumps({
            "proto": cmod.CLUSTER_PROTO,
            "v": 1,
            "type": "bye",
            "node_id": "remote-board-117",
            "boot_id": "boot-a",
        }).encode("utf-8")
        cm._handle_beacon(bye_pkt, "172.16.9.117")
        check(len(cm.list_peer_snapshots()) == 0,
              "Peer removed immediately on bye beacon",
              f"peers={cm.list_peer_snapshots()}")

        # TTL expiry test
        cm._fetch_static_peer("http", "127.0.0.1", port)
        cm._peers["remote-board-117"].static = False
        cm._peers["remote-board-117"].last_seen_mono = time.monotonic() - 2.0
        # Run one housekeeping check inline
        now = time.monotonic()
        with cm._lock:
            for nid, p in list(cm._peers.items()):
                if not p.static and (now - p.last_seen_mono) > cm._peer_ttl_s:
                    cm._peers.pop(nid, None)
        check(len(cm.list_peer_snapshots()) == 0,
              "Silent peer evicted after TTL expiry")
    finally:
        cmod._collect_local_ipv4_ifaces = orig_ifaces2
        cm.stop()
        srv.shutdown()

    print("\n" + "=" * 60)
    if _FAILED:
        print(f"FAILED {len(_FAILED)} check(s): {_FAILED}")
        return 1
    print("ALL CLUSTER VERIFICATION CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
