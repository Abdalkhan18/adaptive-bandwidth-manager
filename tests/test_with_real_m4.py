"""
M5 controller + the REAL M4 code (classify/nft.py, classify/monitor/usage.py).

Only the `nft` command is faked (subprocess.run returns made-up JSON counters),
and the clock is faked, so this runs without root. It checks that M4's numbers
drive the controller correctly: first sample 0, averaging of two samples,
lend after 3 idle cycles, restore when the call starts.

Skipped automatically if M4's files are not in the repo yet.
Run:  python3 -m unittest tests.test_with_real_m4 -v
"""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    from classify import nft
    from classify.monitor import usage
    HAVE_M4 = True
except ImportError:
    HAVE_M4 = False

from controller.adaptive import LENT, NORMAL, AdaptiveController
from tests.test_adaptive import POLICY

FULL_POLICY = dict(copy.deepcopy(POLICY), interface="v-lan-gw",
                   clients=[{"ip": "10.0.0.2", "limit_mbps": 10},
                            {"ip": "10.0.0.3", "limit_mbps": 10}],
                   rules=[{"class": "realtime", "proto": "udp", "port": 5202},
                          {"class": "bulk", "proto": "tcp", "port": 5201}])


class FakeNft:
    """Pretends to be the nft command. Keeps byte counters per mark and per client."""
    def __init__(self):
        self.mark_bytes = {0x101: 0, 0x102: 0, 0x201: 0, 0x202: 0, 0: 0}
        self.client_bytes = {"10.0.0.2": 0, "10.0.0.3": 0}
        self.fail = False

    def run(self, args, **kwargs):
        if self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: Operation not permitted")
        if args[:2] == ["nft", "-j"]:
            return SimpleNamespace(returncode=0, stdout=self.json(), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")   # nft -f -, delete table

    def json(self):
        items = [{"metainfo": {"json_schema_version": 1}}]
        for ip, b in self.client_bytes.items():
            items.append({"rule": {"chain": "acct", "expr": [
                {"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "daddr"}},
                           "right": ip}},
                {"counter": {"packets": 1, "bytes": b}}]}})
        for mark, b in self.mark_bytes.items():
            items.append({"rule": {"chain": "acct", "expr": [
                {"match": {"op": "==", "left": {"meta": {"key": "oifname"}}, "right": "v-lan-gw"}},
                {"match": {"op": "==", "left": {"meta": {"key": "mark"}}, "right": mark}},
                {"counter": {"packets": 1, "bytes": b}}]}})
        return json.dumps({"nftables": items})

    def traffic(self, seconds, bulk_mbps, call_mbps):
        """Client 1 downloads (mark 0x201), client 2 is on the call (mark 0x102)."""
        bulk = int(bulk_mbps * 1e6 / 8 * seconds)
        call = int(call_mbps * 1e6 / 8 * seconds)
        self.mark_bytes[0x201] += bulk
        self.mark_bytes[0x102] += call
        self.client_bytes["10.0.0.2"] += bulk
        self.client_bytes["10.0.0.3"] += call


@unittest.skipUnless(HAVE_M4, "M4 (classify/nft.py, classify/monitor/usage.py) not in the repo")
class RealM4Tests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeNft()
        self.now = 1000.0
        clock = SimpleNamespace(time=lambda: self.now)
        patches = [mock.patch.object(nft.subprocess, "run", self.fake.run),
                   mock.patch.object(usage.subprocess, "run", self.fake.run),
                   mock.patch.object(usage, "time", clock),
                   mock.patch("builtins.print")]           # M4 prints a lot
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.assertTrue(nft.apply_rules(copy.deepcopy(FULL_POLICY)))
        self.tc_calls = []
        self.ctl = AdaptiveController(copy.deepcopy(FULL_POLICY),
                                      lambda n, a, b: self.tc_calls.append((n, a, b)),
                                      log=lambda *a, **k: None)

    def cycle(self, call_mbps, bulk_mbps=12.0):
        """One 2-second poll: traffic flows, then M5 reads M4 and decides."""
        self.fake.traffic(2, bulk_mbps, call_mbps)
        self.now += 2
        class_usage = usage.get_class_usage()
        return class_usage, self.ctl.step(class_usage)

    def test_first_reading_is_zero_and_shape_is_right(self):
        first = usage.get_class_usage()
        self.assertEqual(first, {"realtime": 0, "bulk": 0, "default": 0})
        self.ctl.step(first)
        self.assertEqual(self.ctl.idle_count, 0)          # ignored by M5

    def test_rates_are_converted_to_mbps(self):
        self.cycle(0)                                     # first reading
        class_usage, _ = self.cycle(2.0)
        self.assertAlmostEqual(class_usage["bulk"], 12.0, places=1)
        self.assertAlmostEqual(class_usage["realtime"], 2.0, places=1)
        self.assertEqual(usage.get_usage()["10.0.0.3"], 0)   # get_usage keeps its own first sample

    def test_call_off_on_off(self):
        modes = [self.cycle(0)[1]]                        # warm-up
        modes += [self.cycle(0)[1] for _ in range(3)]     # 3 idle -> LENT
        self.assertEqual(modes, [NORMAL, NORMAL, NORMAL, LENT])
        self.assertEqual(self.tc_calls, [("bulk", 2, 20)])

        realtime, mode = self.cycle(2.0, bulk_mbps=18)    # call starts
        self.assertGreater(realtime["realtime"], 0.2)
        self.assertEqual(mode, NORMAL)                    # restored in the first cycle
        self.assertEqual(self.tc_calls[-1], ("bulk", 2, 12))

        self.cycle(2.0)
        # call stops. M4 averages the last two readings, so the first quiet
        # cycle still shows ~1 Mbps -> still active. That is one extra cycle.
        realtime, _ = self.cycle(0)
        self.assertAlmostEqual(realtime["realtime"], 1.0, places=1)
        self.assertEqual(self.ctl.idle_count, 0)
        modes = [self.cycle(0)[1] for _ in range(3)]
        self.assertEqual(modes, [NORMAL, NORMAL, LENT])

    def test_nft_read_error_skips_the_cycle(self):
        self.cycle(0)
        self.cycle(0)
        self.fake.fail = True
        self.now += 2
        broken = usage.get_class_usage()
        self.assertEqual(broken, {})
        self.ctl.step(broken)
        self.assertEqual(self.ctl.idle_count, 1)          # not counted
        self.assertEqual(self.ctl.mode, NORMAL)

    def test_apply_rules_failure_returns_false(self):
        self.fake.fail = True
        self.assertIs(nft.apply_rules(copy.deepcopy(FULL_POLICY)), False)


if __name__ == "__main__":
    unittest.main()
