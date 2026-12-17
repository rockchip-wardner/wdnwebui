import tempfile
import unittest
from pathlib import Path

from wdn_ip_announce.network import Endpoint, select_endpoints


def addr(ifname, entries, link_type="ether"):
    return {
        "ifindex": 1,
        "ifname": ifname,
        "link_type": link_type,
        "addr_info": entries,
    }


def v4(local, prefixlen=24, dynamic=False, valid_life_time=None, scope="global"):
    return {
        "family": "inet",
        "local": local,
        "prefixlen": prefixlen,
        "scope": scope,
        "dynamic": dynamic,
        "valid_life_time": (
            3600 if dynamic else (valid_life_time or 4294967295)
        ),
    }


class SelectEndpointsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sysfs = Path(self.tmp.name)
        for name, wireless in (
            ("enP2p33s0", False),
            ("wlan1", True),
            ("wlan0", True),
            ("veth-a", False),
            ("dummy0", False),
        ):
            base = self.sysfs / name
            base.mkdir(parents=True)
            if name not in ("dummy0",):
                (base / "device").mkdir()
            if wireless:
                (base / "wireless").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_current_board_dual_address_picks_default_source(self):
        result = select_endpoints(
            [
                addr(
                    "enP2p33s0",
                    [
                        v4("172.16.9.117", dynamic=True),
                        v4("192.168.100.20"),
                    ],
                )
            ],
            [
                {
                    "dst": "default",
                    "gateway": "172.16.9.1",
                    "dev": "enP2p33s0",
                    "prefsrc": "172.16.9.117",
                }
            ],
            sysfs_root=self.sysfs,
        )
        self.assertEqual(result, (Endpoint("wired", "enP2p33s0", "172.16.9.117"),))

    def test_gateway_subnet_beats_dynamic_and_falls_back_to_dynamic(self):
        addrs = [
            addr(
                "enP2p33s0",
                [v4("10.0.0.5", dynamic=True), v4("192.168.1.8")],
            )
        ]
        routes = [
            {
                "dst": "default",
                "gateway": "192.168.1.1",
                "dev": "enP2p33s0",
            }
        ]
        self.assertEqual(
            select_endpoints(addrs, routes, sysfs_root=self.sysfs)[0].ip,
            "192.168.1.8",
        )
        self.assertEqual(
            select_endpoints(addrs, [], sysfs_root=self.sysfs)[0].ip,
            "10.0.0.5",
        )

    def test_lowest_metric_default_route_supplies_prefsrc(self):
        addrs = [
            addr(
                "enP2p33s0",
                [v4("10.0.0.5", dynamic=True), v4("192.168.1.8")],
            )
        ]
        routes = [
            {
                "dst": "default",
                "gateway": "192.168.1.1",
                "dev": "enP2p33s0",
                "metric": 1000,
                "prefsrc": "192.168.1.8",
            },
            {
                "dst": "default",
                "gateway": "10.0.0.1",
                "dev": "enP2p33s0",
                "metric": 100,
                "prefsrc": "10.0.0.5",
            },
        ]
        self.assertEqual(
            select_endpoints(addrs, routes, sysfs_root=self.sysfs)[0].ip,
            "10.0.0.5",
        )

    def test_orders_wired_then_wireless_by_name(self):
        result = select_endpoints(
            [
                addr("wlan1", [v4("192.168.3.2")]),
                addr("wlan0", [v4("192.168.2.2")]),
                addr("enP2p33s0", [v4("192.168.1.2")]),
            ],
            [],
            sysfs_root=self.sysfs,
        )
        self.assertEqual(
            [(e.kind, e.ifname) for e in result],
            [
                ("wired", "enP2p33s0"),
                ("wireless", "wlan0"),
                ("wireless", "wlan1"),
            ],
        )

    def test_skips_virtual_link_local_loopback_ipv6_and_non_global(self):
        result = select_endpoints(
            [
                addr("veth-a", [v4("172.17.0.2")]),
                addr("dummy0", [v4("10.9.9.9")]),
                addr(
                    "enP2p33s0",
                    [
                        v4("169.254.3.4"),
                        v4("127.0.0.1"),
                        v4("10.2.3.4", scope="link"),
                        {
                            "family": "inet6",
                            "local": "fd00::1",
                            "prefixlen": 64,
                            "scope": "global",
                        },
                        v4("192.168.50.8"),
                    ],
                ),
            ],
            [],
            sysfs_root=self.sysfs,
        )
        self.assertEqual(result, (Endpoint("wired", "enP2p33s0", "192.168.50.8"),))

    def test_extra_interface_overrides_physical_check(self):
        result = select_endpoints(
            [addr("veth-a", [v4("172.17.0.2")])],
            [],
            sysfs_root=self.sysfs,
            extras=("veth-a",),
        )
        self.assertEqual(result, (Endpoint("wired", "veth-a", "172.17.0.2"),))

    def test_no_ipv4_returns_empty(self):
        self.assertEqual(
            select_endpoints(
                [addr("enP2p33s0", [v4("169.254.1.2")])],
                [],
                sysfs_root=self.sysfs,
            ),
            (),
        )


if __name__ == "__main__":
    unittest.main()
