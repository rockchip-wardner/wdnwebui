import unittest

from wdn_ip_announce.engine import AnnouncementEngine
from wdn_ip_announce.network import Endpoint


WIRED = Endpoint("wired", "enP2p33s0", "172.16.9.117")
WLAN0 = Endpoint("wireless", "wlan0", "192.168.2.25")
WLAN1 = Endpoint("wireless", "wlan1", "192.168.3.25")
WIRED2 = Endpoint("wired", "enP2p33s0", "172.16.9.118")


def engine():
    return AnnouncementEngine(
        start_time=0,
        stability_seconds=4,
        collection_seconds=8,
        boot_deadline_seconds=25,
    )


class EngineBootTest(unittest.TestCase):
    def test_boot_no_address_prompts_once_at_deadline(self):
        e = engine()
        self.assertIsNone(e.observe((), 24.9))
        a = e.observe((), 25)
        self.assertTrue(a.prompt)
        self.assertIsNone(e.observe((), 30))
        self.assertIsNone(e.observe((), 60))

    def test_boot_waits_collection_window_then_announces_full(self):
        e = engine()
        self.assertIsNone(e.observe((WIRED,), 1))
        self.assertIsNone(e.observe((WIRED,), 8.9))
        a = e.observe((WIRED,), 9)
        self.assertFalse(a.prompt)
        self.assertEqual([i.ip for i in a.items], ["172.16.9.117"])
        self.assertEqual(a.reason, "boot-addresses")
        self.assertIsNone(e.observe((WIRED,), 12))

    def test_boot_combines_ethernet_and_wifi_when_both_arrive_in_window(self):
        e = engine()
        e.observe((WIRED,), 1)
        e.observe((WIRED, WLAN0), 4)
        self.assertIsNone(e.observe((WIRED, WLAN0), 8))
        a = e.observe((WIRED, WLAN0), 9)
        self.assertEqual(
            [(i.kind, i.ip, i.ordinal, i.total) for i in a.items],
            [
                ("wired", "172.16.9.117", 1, 1),
                ("wireless", "192.168.2.25", 1, 1),
            ],
        )

    def test_slow_wifi_is_announced_incrementally(self):
        e = engine()
        e.observe((WIRED,), 1)
        first = e.observe((WIRED,), 9)
        self.assertEqual(len(first.items), 1)
        e.observe((WIRED, WLAN0), 14)
        self.assertIsNone(e.observe((WIRED, WLAN0), 17.9))
        delta = e.observe((WIRED, WLAN0), 18)
        self.assertEqual(delta.reason, "address-changed")
        self.assertEqual([i.ifname for i in delta.items], ["wlan0"])

    def test_unstable_at_deadline_waits_for_stability(self):
        e = engine()
        e.observe((WIRED,), 12)
        e.observe((WIRED2,), 24)
        self.assertIsNone(e.observe((WIRED2,), 27))
        a = e.observe((WIRED2,), 28)
        self.assertEqual(a.items[0].ip, "172.16.9.118")


class EngineRunningTest(unittest.TestCase):
    def boot(self, snapshot=(WIRED,)):
        e = engine()
        e.observe(snapshot, 0)
        e.observe(snapshot, 8)
        return e

    def test_same_address_renewal_does_not_repeat(self):
        e = self.boot()
        self.assertIsNone(e.observe((WIRED,), 20))
        self.assertIsNone(e.observe((Endpoint("wired", "enP2p33s0", WIRED.ip),), 30))

    def test_changed_address_announced_after_stability(self):
        e = self.boot()
        e.observe((WIRED2,), 30)
        self.assertIsNone(e.observe((WIRED2,), 33.9))
        a = e.observe((WIRED2,), 34)
        self.assertEqual(a.reason, "address-changed")
        self.assertEqual([i.ip for i in a.items], ["172.16.9.118"])

    def test_only_removal_is_silent_until_all_lost(self):
        e = self.boot((WIRED, WLAN0))
        e.observe((WLAN0,), 30)
        self.assertIsNone(e.observe((WLAN0,), 34))
        e.observe((), 40)
        prompt = e.observe((), 44)
        self.assertTrue(prompt.prompt)
        self.assertIsNone(e.observe((), 60))

    def test_network_back_announces_full(self):
        e = self.boot((WIRED,))
        e.observe((), 20)
        e.observe((), 24)  # loss prompt
        e.observe((WLAN0,), 30)
        back = e.observe((WLAN0,), 34)
        self.assertEqual(back.reason, "network-back")
        self.assertEqual([i.ip for i in back.items], [WLAN0.ip])

    def test_two_wireless_delta_keeps_ordinal_from_full_snapshot(self):
        e = self.boot((WLAN0, WLAN1))
        changed = Endpoint("wireless", "wlan1", "192.168.3.99")
        e.observe((WLAN0, changed), 20)
        a = e.observe((WLAN0, changed), 24)
        self.assertEqual(len(a.items), 1)
        self.assertEqual((a.items[0].ordinal, a.items[0].total), (2, 2))

    def test_manual_replay_does_not_duplicate_when_stable(self):
        e = self.boot()
        manual = e.manual((WIRED,))
        self.assertEqual(manual.reason, "manual")
        self.assertIsNone(e.observe((WIRED,), 24))


if __name__ == "__main__":
    unittest.main()
