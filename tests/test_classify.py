"""
Tests for M4's classifier and usage monitor (classify/nft.py, classify/monitor/usage.py).

RulesTest / UsageTest: no root. The `nft` command and the clock are faked.
RealNftTest: only as root with nftables installed. Loads M4's real ruleset into
a throwaway network namespace and reads the real counters back through M4's parser.
"""

import json
import os
import shutil
import subprocess
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from classify import nft
from classify.monitor import usage
from tests.test_with_real_m4 import FakeNft

POLICY = {
    "interface": "v-lan-gw",
    "total_mbps": 20,
    "classes": {
        "realtime": {"priority": 1, "min_mbps": 6, "max_mbps": 20},
        "bulk": {"priority": 3, "min_mbps": 2, "max_mbps": 20, "normal_max_mbps": 12},
    },
    "clients": [{"ip": "10.0.0.2", "limit_mbps": 10}, {"ip": "10.0.0.3", "limit_mbps": 10}],
    "rules": [{"class": "realtime", "proto": "udp", "port": 5202},
              {"class": "bulk", "proto": "tcp", "port": 5201}],
}


class RulesTest(unittest.TestCase):
    """The nftables rules M4 generates (Team Guide, M4 steps 1-3)."""

    def test_mark_numbering_matches_guide(self):
        self.assertEqual(nft.makeMark(1, 2), "0x102")
        self.assertEqual(nft.makeMark(2, 1), "0x201")
        self.assertEqual(nft.getClassNumbers(POLICY), {"realtime": 1, "bulk": 2})

    def test_download_direction_is_sport_towards_client(self):
        """Downloads flow server -> client: ip daddr <client> + sport <port>; and the reverse."""
        rules = nft.buildMarkingRules(POLICY)
        self.assertIn("add rule ip shaper mark_pkts ip daddr 10.0.0.2 tcp sport 5201 "
                      "meta mark 0 meta mark set 0x201", rules)
        self.assertIn("add rule ip shaper mark_pkts ip saddr 10.0.0.2 tcp dport 5201 "
                      "meta mark 0 meta mark set 0x201", rules)
        self.assertIn("add rule ip shaper mark_pkts ip daddr 10.0.0.3 udp sport 5202 "
                      "meta mark 0 meta mark set 0x102", rules)
        self.assertEqual(len(rules), 2 * 2 * 2)          # rules x clients x both directions

    def test_first_rule_wins(self):
        """Every marking rule only touches unmarked packets (meta mark 0)."""
        for r in nft.buildMarkingRules(POLICY):
            self.assertIn("meta mark 0 meta mark set", r)

    def test_proto_any_with_port_becomes_tcp_and_udp(self):
        p = dict(POLICY, rules=[{"class": "bulk", "proto": "any", "port": 8080}])
        rules = nft.buildMarkingRules(p)
        self.assertTrue(any("tcp sport 8080" in r for r in rules))
        self.assertTrue(any("udp sport 8080" in r for r in rules))

    def test_rule_with_remote_ip(self):
        p = dict(POLICY, rules=[{"class": "bulk", "proto": "any", "ip": "192.168.100.9"}])
        rules = nft.buildMarkingRules(p)
        self.assertIn("add rule ip shaper mark_pkts ip saddr 192.168.100.9 ip daddr 10.0.0.2  "
                      "meta mark 0 meta mark set 0x201", rules)

    def test_rule_for_one_client_only(self):
        p = dict(POLICY, rules=[{"class": "realtime", "proto": "udp", "ip": "10.0.0.3"}])
        rules = nft.buildMarkingRules(p)
        self.assertTrue(all("10.0.0.2" not in r for r in rules))
        self.assertTrue(any("ip daddr 10.0.0.3" in r and "0x102" in r for r in rules))

    def test_accounting_rules(self):
        acct = nft.buildAccountingRules(POLICY)
        self.assertIn("add rule ip shaper acct ip daddr 10.0.0.2 counter", acct)
        self.assertIn('add rule ip shaper acct oifname "v-lan-gw" meta mark 0x202 counter', acct)
        self.assertIn('add rule ip shaper acct oifname "v-lan-gw" meta mark 0 counter', acct)
        self.assertEqual(len(acct), 2 + 2 * 2 + 1)       # clients + leaves + default

    def test_check_rules(self):
        self.assertIsNone(nft.checkRules(POLICY))
        self.assertIn("unknown class", nft.checkRules(dict(POLICY, rules=[{"class": "video", "port": 1}])))
        self.assertIn("ip or a port", nft.checkRules(dict(POLICY, rules=[{"class": "bulk"}])))

    def test_apply_loads_everything_in_one_nft_call(self):
        calls = []

        def fake_run(args, **kw):
            calls.append((args, kw.get("input")))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(nft.subprocess, "run", fake_run), mock.patch("builtins.print"):
            self.assertTrue(nft.apply_rules(POLICY))
        self.assertEqual(len(calls), 1)
        args, script = calls[0]
        self.assertEqual(args, ["nft", "-f", "-"])
        self.assertTrue(script.startswith("add table ip shaper\ndelete table ip shaper\nadd table ip shaper"))
        self.assertIn("type filter hook forward priority -150", script)    # marking first
        self.assertIn("type filter hook forward priority 0", script)       # then counting

    def test_apply_failure_returns_false(self):
        fail = lambda args, **kw: SimpleNamespace(returncode=1, stdout="", stderr="Error: syntax")
        with mock.patch.object(nft.subprocess, "run", fail), mock.patch("builtins.print"):
            self.assertFalse(nft.apply_rules(POLICY))
            self.assertFalse(nft.apply_rules(dict(POLICY, rules=[{"class": "nope", "port": 1}])))


class UsageTest(unittest.TestCase):
    """Byte counters -> Mbit/s (Team Guide, M4 step 4)."""

    def setUp(self):
        self.fake = FakeNft()
        self.now = 1000.0
        for p in (mock.patch.object(nft.subprocess, "run", self.fake.run),
                  mock.patch.object(usage.subprocess, "run", self.fake.run),
                  mock.patch.object(usage, "time", SimpleNamespace(time=lambda: self.now)),
                  mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)
        nft.apply_rules(POLICY)

    def tick(self, secs=2.0, bulk=0.0, call=0.0):
        self.fake.traffic(secs, bulk, call)
        self.now += secs

    def test_first_sample_is_zero(self):
        self.assertEqual(usage.get_class_usage(), {"realtime": 0, "bulk": 0, "default": 0})
        self.assertEqual(usage.get_usage(), {"10.0.0.2": 0, "10.0.0.3": 0})

    def test_rate_formula(self):
        usage.get_class_usage(); usage.get_usage()
        self.tick(bulk=10.0, call=2.0)                   # 10 Mbit/s to client 1, 2 Mbit/s call
        self.assertEqual(usage.get_class_usage(), {"realtime": 2.0, "bulk": 10.0, "default": 0})
        self.assertEqual(usage.get_usage(), {"10.0.0.2": 10.0, "10.0.0.3": 2.0})

    def test_average_of_last_two_readings(self):
        usage.get_class_usage()
        self.tick(bulk=10.0)
        usage.get_class_usage()
        self.tick(bulk=4.0)
        self.assertEqual(usage.get_class_usage()["bulk"], 7.0)      # (10 + 4) / 2
        self.tick(bulk=4.0)
        self.assertEqual(usage.get_class_usage()["bulk"], 4.0)      # only the last two count

    def test_counter_reset_is_not_negative(self):
        usage.get_class_usage()
        self.tick(bulk=10.0)
        usage.get_class_usage()
        self.fake.mark_bytes[0x201] = int(2.0 * 1e6 / 8 * 2)       # counters restarted from 0
        self.now += 2
        self.assertGreaterEqual(usage.get_class_usage()["bulk"], 0)

    def test_nft_failure_returns_empty(self):
        self.fake.fail = True
        self.assertEqual(usage.get_class_usage(), {})
        self.assertEqual(usage.get_usage(), {})

    def test_reapplying_rules_resets_history(self):
        usage.get_class_usage()
        self.tick(bulk=10.0)
        self.assertEqual(usage.get_class_usage()["bulk"], 10.0)
        nft.apply_rules(POLICY)                                      # new table: counters reset
        self.assertEqual(usage.get_class_usage()["bulk"], 0)          # first sample again

    def test_cleanup(self):
        self.assertTrue(nft.cleanup())


def _real_nft_possible():
    return os.geteuid() == 0 and shutil.which("nft") and shutil.which("ip")


@unittest.skipUnless(_real_nft_possible(), "needs root and nftables (run in the lab VM)")
class RealNftTest(unittest.TestCase):
    """M4's real ruleset in a real kernel (throwaway namespace), read back by M4's parser."""

    def setUp(self):
        self.ns = "m4test-" + uuid.uuid4().hex[:6]
        subprocess.run(["ip", "netns", "add", self.ns], check=True)
        self.addCleanup(subprocess.run, ["ip", "netns", "del", self.ns])
        real_run = subprocess.run

        def in_ns(cmd, *a, **k):
            if cmd and cmd[0] == "nft":
                cmd = ["ip", "netns", "exec", self.ns] + list(cmd)
            return real_run(cmd, *a, **k)
        for p in (mock.patch.object(nft.subprocess, "run", in_ns),
                  mock.patch.object(usage.subprocess, "run", in_ns),
                  mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def test_real_ruleset_loads_and_parses(self):
        self.assertTrue(nft.apply_rules(POLICY))
        self.assertTrue(nft.apply_rules(POLICY))             # re-apply replaces it cleanly
        out = subprocess.run(["ip", "netns", "exec", self.ns, "nft", "-j", "list", "table", "ip", "shaper"],
                             capture_output=True, text=True, check=True).stdout
        json.loads(out)
        clients, marks = usage.readCounters()
        self.assertEqual(set(clients), {"10.0.0.2", "10.0.0.3"})
        self.assertEqual(set(marks), {0x101, 0x102, 0x201, 0x202, 0})
        self.assertEqual(usage.get_class_usage(), {"realtime": 0, "bulk": 0, "default": 0})
        self.assertTrue(nft.cleanup())
        tables = subprocess.run(["ip", "netns", "exec", self.ns, "nft", "list", "tables"],
                                capture_output=True, text=True).stdout
        self.assertNotIn("shaper", tables)


if __name__ == "__main__":
    unittest.main()
