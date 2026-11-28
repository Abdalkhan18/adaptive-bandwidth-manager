"""
Tests for M3's tc enforcer (enforcer/tc.py).

FakeTcTest: no root needed. `run_tc` is replaced by a fake that records every
command and can be told to fail, so we check the exact tc commands we build.

RealTcTest: only runs as root with tc installed and the sch_htb, sch_fq_codel
and cls_fw kernel modules available (the lab VM). It builds the real tree on a
veth pair inside a throwaway network namespace and checks it with tc itself.
"""

import os
import shutil
import subprocess
import unittest
import uuid
from unittest import mock

from enforcer import tc

POLICY = {
    "interface": "v-lan-gw",
    "total_mbps": 20,
    "poll_seconds": 2,
    "classes": {
        "realtime": {"priority": 1, "min_mbps": 6, "max_mbps": 20},
        "bulk": {"priority": 3, "min_mbps": 2, "max_mbps": 20, "normal_max_mbps": 12},
    },
    "clients": [
        {"ip": "10.0.0.2", "limit_mbps": 10},
        {"ip": "10.0.0.3", "limit_mbps": 10},
        {"ip": "10.0.0.4", "limit_mbps": 10},
    ],
    "rules": [],
}


def cmd(*parts):
    return " ".join(str(p) for p in parts)


class FakeTc:
    """Stands in for tc.run_tc. Records commands; fails any command containing `fail_on`."""

    def __init__(self):
        self.calls = []
        self.fail_on = None
        self.fail_msg = "Error: something went wrong."
        self.has_tree = False
        self.stdout = ""

    def __call__(self, args):
        line = " ".join(str(a) for a in args)
        self.calls.append(line)
        if self.fail_on and self.fail_on in line:
            raise tc.TcError(f"`tc {line}` failed: {self.fail_msg}")
        if line.startswith("qdisc del") and line.endswith("root"):
            if not self.has_tree:
                raise tc.TcError(f"`tc {line}` failed: Error: Cannot delete qdisc with handle of zero.")
            self.has_tree = False
        if line.startswith("qdisc add") and " root " in line:
            self.has_tree = True
        return self.stdout


def _reset_features():
    tc.FEATURES.update(leaf_qdisc="fq_codel", filter="fw")


class FakeTcTest(unittest.TestCase):
    def setUp(self):
        tc._reset_state()
        _reset_features()
        self.addCleanup(_reset_features)
        self.fake = FakeTc()
        patcher = mock.patch.object(tc, "run_tc", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.nft_scripts = []
        nft_patcher = mock.patch.object(tc, "run_nft", self.nft_scripts.append)
        nft_patcher.start()
        self.addCleanup(nft_patcher.stop)
        self.addCleanup(tc._reset_state)

    # ---- numbering (Team Guide 4.3) --------------------------------------

    def test_numbering_is_hex(self):
        self.assertEqual(tc.class_id(1), "1:10")
        self.assertEqual(tc.class_id(2), "1:20")
        self.assertEqual(tc.leaf_id(1, 2), "1:102")
        self.assertEqual(tc.mark(1, 2), "0x102")
        self.assertEqual(tc.mark(2, 3), "0x203")
        self.assertEqual(tc.class_id(10), "1:a0")          # class 10 is 'a' in hex

    def test_units_are_kbit_not_mbps(self):
        self.assertEqual(tc.rate_arg(tc.kbit(6)), "6000kbit")
        self.assertEqual(tc.rate_arg(tc.kbit(2 / 3)), "667kbit")

    # ---- apply_policy ----------------------------------------------------

    def test_tree_matches_team_guide(self):
        tc.apply_policy(POLICY)
        c = self.fake.calls
        d = "dev v-lan-gw"
        expected = [
            cmd("qdisc add", d, "root handle 1: htb default f0"),
            cmd("class add", d, "parent 1: classid 1:1 htb rate 20000kbit ceil 20000kbit"),
            cmd("class add", d, "parent 1:1 classid 1:10 htb rate 6000kbit ceil 20000kbit prio 1"),
            cmd("class add", d, "parent 1:1 classid 1:20 htb rate 2000kbit ceil 12000kbit prio 3"),
            cmd("class add", d, "parent 1:1 classid 1:f0 htb rate 1000kbit ceil 20000kbit prio 4"),
            cmd("class add", d, "parent 1:10 classid 1:102 htb rate 2000kbit ceil 10000kbit prio 1"),
            cmd("class add", d, "parent 1:20 classid 1:201 htb rate 667kbit ceil 10000kbit prio 3"),
            cmd("qdisc add", d, "parent 1:201 handle 201: fq_codel"),
            cmd("qdisc add", d, "parent 1:f0 handle f0: fq_codel"),
            cmd("filter add", d, "parent 1: protocol ip prio 1 handle 0x102 fw flowid 1:102"),
            cmd("filter add", d, "parent 1: protocol ip prio 1 handle 0x203 fw flowid 1:203"),
        ]
        for line in expected:
            self.assertIn(line, c)
        # 1 del + root qdisc + root class + 2 classes + default + 6 leaves + 7 fq_codel + 6 filters
        self.assertEqual(len(c), 1 + 1 + 1 + 2 + 1 + 6 + 7 + 6)

    def test_old_root_deleted_first(self):
        tc.apply_policy(POLICY)
        self.assertEqual(self.fake.calls[0], "qdisc del dev v-lan-gw root")

    def test_apply_twice_is_safe(self):
        tc.apply_policy(POLICY)
        first = len(self.fake.calls)
        tc.apply_policy(POLICY)                       # tree exists now: del must succeed
        self.assertEqual(len(self.fake.calls), 2 * first)
        self.assertEqual(self.fake.calls[first], "qdisc del dev v-lan-gw root")

    def test_bulk_starts_at_normal_max(self):
        tc.apply_policy(POLICY)
        self.assertEqual(tc.current_ceilings()["bulk"], 12.0)
        self.assertEqual(tc.current_ceilings()["realtime"], 20.0)

    def test_normal_max_missing_means_max(self):
        policy = {**POLICY, "classes": {"bulk": {"priority": 3, "min_mbps": 2, "max_mbps": 15}}}
        tc.apply_policy(policy)
        self.assertEqual(tc.current_ceilings()["bulk"], 15.0)

    def test_leaf_rate_has_100kbit_floor(self):
        policy = {**POLICY, "classes": {"tiny": {"priority": 2, "min_mbps": 0.2, "max_mbps": 5}}}
        tc.apply_policy(policy)
        self.assertTrue(any("classid 1:101 htb rate 100kbit" in c for c in self.fake.calls))

    def test_leaf_ceil_never_below_rate(self):
        policy = {**POLICY,
                  "classes": {"rt": {"priority": 1, "min_mbps": 9, "max_mbps": 20}},
                  "clients": [{"ip": "10.0.0.2", "limit_mbps": 1}]}
        tc.apply_policy(policy)
        self.assertTrue(any("classid 1:101 htb rate 9000kbit ceil 9000kbit" in c
                            for c in self.fake.calls))

    def test_prio_clamped_to_htb_range(self):
        policy = {**POLICY, "classes": {"x": {"priority": 9, "min_mbps": 1, "max_mbps": 5}}}
        tc.apply_policy(policy)
        self.assertTrue(any("classid 1:10 htb rate 1000kbit ceil 5000kbit prio 7" in c
                            for c in self.fake.calls))
        self.assertTrue(any("classid 1:f0" in c and c.endswith("prio 7") for c in self.fake.calls))

    def test_uses_m2_derived_numbers(self):
        """M2's validator adds class_num/client_num; M3 must use the same numbers."""
        from policy.validator import validate_policy
        policy = validate_policy({k: v for k, v in POLICY.items() if k != "rules"})
        tc.apply_policy(policy)
        for client in policy["clients"]:
            for cname, m in client["marks"].items():
                line = cmd("filter add dev v-lan-gw parent 1: protocol ip prio 1 handle",
                           m["mark"], "fw flowid", m["leaf_id"])
                self.assertIn(line, self.fake.calls)

    def test_marks_match_m4(self):
        """M4's nft rules must set exactly the marks our fw filters look for."""
        from classify import nft
        tc.apply_policy(POLICY)
        filters = {c.split(" handle ")[1].split()[0] for c in self.fake.calls if "fw flowid" in c}
        m4 = {nft.makeMark(c, n) for c in (1, 2) for n in (1, 2, 3)}
        self.assertEqual(filters, m4)

    def test_failure_raises_with_stderr_and_cleans_up(self):
        self.fake.fail_on = "parent 1:20 classid 1:202"
        self.fake.fail_msg = "Error: Invalid argument."
        with self.assertRaises(tc.TcError) as ctx:
            tc.apply_policy(POLICY)
        self.assertIn("Invalid argument", str(ctx.exception))
        self.assertEqual(self.fake.calls[-1], "qdisc del dev v-lan-gw root")   # half tree removed
        self.assertFalse(self.fake.has_tree)
        with self.assertRaises(tc.TcError):
            tc.update_class("bulk", 2, 20)                                     # state was reset

    def test_fallback_when_fq_codel_missing(self):
        self.fake.fail_on = "fq_codel"
        self.fake.fail_msg = "Error: Specified qdisc kind is unknown."
        with mock.patch("builtins.print"):
            tc.apply_policy(POLICY)
        self.assertIn("qdisc add dev v-lan-gw parent 1:201 handle 201: pfifo limit 100",
                      self.fake.calls)
        self.assertEqual(tc._state["features"]["leaf_qdisc"], "pfifo")
        self.assertTrue(self.fake.has_tree)

    def test_fallback_when_fw_missing(self):
        self.fake.fail_on = " fw "
        self.fake.fail_msg = "Error: TC classifier not found."
        with mock.patch("builtins.print"):
            tc.apply_policy(POLICY)
        self.assertEqual(tc.FEATURES["filter"], "nft-priority")
        last_build = max(i for i, c in enumerate(self.fake.calls) if "root handle 1: htb" in c)
        self.assertFalse(any(" fw " in c for c in self.fake.calls[last_build:]))
        script = self.nft_scripts[-1]
        self.assertIn('add rule ip m3_classify to_class oifname "v-lan-gw" '
                      "meta mark 0x102 meta priority set 1:102", script)
        self.assertIn("hook postrouting", script)
        self.assertEqual(script.count("meta priority set"), 6)
        tc.cleanup()
        self.assertIn("delete table ip m3_classify", self.nft_scripts[-1])

    def test_fw_mode_removes_old_nft_table(self):
        tc.apply_policy(POLICY)
        self.assertIn("delete table ip m3_classify", self.nft_scripts[-1])

    def test_no_fallback_for_other_errors(self):
        self.fake.fail_on = "fq_codel"
        self.fake.fail_msg = "Error: Exclusivity flag on, cannot modify."
        with self.assertRaises(tc.TcError):
            tc.apply_policy(POLICY)
        self.assertEqual(tc.FEATURES["leaf_qdisc"], "fq_codel")

    def test_interface_change_cleans_old_interface(self):
        tc.apply_policy(POLICY)
        self.fake.calls.clear()
        tc.apply_policy({**POLICY, "interface": "eth9"})
        self.assertEqual(self.fake.calls[0], "qdisc del dev v-lan-gw root")
        self.assertIn("qdisc add dev eth9 root handle 1: htb default f0", self.fake.calls)

    # ---- update_class ----------------------------------------------------

    def test_update_class_repeats_parent_classid_prio(self):
        tc.apply_policy(POLICY)
        self.fake.calls.clear()
        tc.update_class("bulk", 2, 20)
        self.assertEqual(self.fake.calls,
                         ["class change dev v-lan-gw parent 1:1 classid 1:20 "
                          "htb rate 2000kbit ceil 20000kbit prio 3"])
        self.assertEqual(tc.current_ceilings()["bulk"], 20.0)
        tc.update_class("bulk", 2, 12)
        self.assertEqual(tc.current_ceilings()["bulk"], 12.0)

    def test_update_class_new_min_updates_leaves(self):
        tc.apply_policy(POLICY)
        self.fake.calls.clear()
        tc.update_class("bulk", 3, 12)
        self.assertEqual(len(self.fake.calls), 1 + 3)
        self.assertIn("class change dev v-lan-gw parent 1:20 classid 1:202 "
                      "htb rate 1000kbit ceil 10000kbit prio 3", self.fake.calls)

    def test_update_default_class(self):
        tc.apply_policy(POLICY)
        tc.update_class("default", 1, 5)
        self.assertIn("class change dev v-lan-gw parent 1:1 classid 1:f0 "
                      "htb rate 1000kbit ceil 5000kbit prio 4", self.fake.calls)

    def test_update_class_errors(self):
        with self.assertRaises(tc.TcError):
            tc.update_class("bulk", 2, 20)                 # before apply_policy
        tc.apply_policy(POLICY)
        with self.assertRaises(tc.TcError):
            tc.update_class("video", 2, 20)                # unknown class
        with self.assertRaises(tc.TcError):
            tc.update_class("bulk", 5, 3)                  # ceil below rate
        self.fake.fail_on = "class change"
        with self.assertRaises(tc.TcError):
            tc.update_class("bulk", 2, 20)                 # tc refuses -> M5 retries
        self.assertEqual(tc.current_ceilings()["bulk"], 12.0)   # state unchanged

    # ---- cleanup -----------------------------------------------------------

    def test_cleanup_is_repeatable(self):
        tc.apply_policy(POLICY)
        self.assertTrue(tc.cleanup())
        self.assertTrue(tc.cleanup())                      # nothing left: still fine
        self.assertTrue(tc.cleanup())
        self.assertFalse(self.fake.has_tree)

    def test_cleanup_without_apply_uses_default_interface(self):
        tc.cleanup()
        self.assertEqual(self.fake.calls, ["qdisc del dev v-lan-gw root"])

    def test_cleanup_real_error_is_raised(self):
        tc.apply_policy(POLICY)
        self.fake.fail_on = "qdisc del"
        self.fake.fail_msg = 'Cannot find device "v-lan-gw"'
        with self.assertRaises(tc.TcError):
            tc.cleanup()

    # ---- stats -------------------------------------------------------------

    TEXT = """class htb 1:1 root rate 20Mbit ceil 20Mbit burst 1600b cburst 1600b
 Sent 5000000 bytes 3400 pkt (dropped 0, overlimits 12 requeues 0)
 backlog 0b 0p requeues 0
class htb 1:20 parent 1:1 prio 3 rate 2Mbit ceil 12Mbit burst 1600b cburst 1600b
 Sent 4000000 bytes 2700 pkt (dropped 7, overlimits 30 requeues 0)
class htb 1:201 parent 1:20 leaf 201: prio 3 rate 667Kbit ceil 10Mbit burst 1599b cburst 1600b
 Sent 4000000 bytes 2700 pkt (dropped 7, overlimits 30 requeues 0)
class fq_codel 201:1d parent 201:
 (dropped 0, overlimits 0 requeues 0)
"""

    def test_parse_text_stats(self):
        raw = tc.parse_class_text(self.TEXT)
        self.assertEqual(raw["1:20"]["bytes"], 4000000)
        self.assertEqual(raw["1:20"]["drops"], 7)
        self.assertEqual(raw["1:20"]["ceil_mbps"], 12.0)
        self.assertAlmostEqual(raw["1:201"]["rate_mbps"], 0.667)
        self.assertNotIn("201:1d", raw)                    # fq_codel flows are not HTB classes

    def test_get_tc_stats_text_fallback(self):
        """iproute2 6.1 (Ubuntu 24.04) prints text even with -j."""
        tc.apply_policy(POLICY)
        self.fake.stdout = self.TEXT
        stats = tc.get_tc_stats()
        self.assertEqual(stats["bulk"]["classid"], "1:20")
        self.assertEqual(stats["bulk"]["drops"], 7)
        self.assertEqual(stats["bulk"]["clients"]["10.0.0.2"]["bytes"], 4000000)
        self.assertEqual(stats["total"]["bytes"], 5000000)
        self.assertTrue(stats["realtime"].get("missing"))
        self.assertIn("-j -s class show dev v-lan-gw", self.fake.calls)

    def test_get_tc_stats_json(self):
        tc.apply_policy(POLICY)
        self.fake.stdout = ('[{"class":"htb","handle":"1:20","parent":"1:1","prio":3,'
                            '"rate":250000,"ceil":1500000,'
                            '"stats":{"bytes":99,"packets":3,"drops":1,"overlimits":2}}]')
        stats = tc.get_tc_stats()
        self.assertEqual(stats["bulk"]["bytes"], 99)
        self.assertEqual(stats["bulk"]["ceil_mbps"], 12.0)
        self.assertEqual(stats["bulk"]["rate_mbps"], 2.0)

    def test_parse_rate(self):
        self.assertEqual(tc.parse_rate("12Mbit"), 12e6)
        self.assertEqual(tc.parse_rate("667Kbit"), 667e3)
        self.assertEqual(tc.parse_rate("1Gbit"), 1e9)
        self.assertEqual(tc.parse_rate("800bit"), 800)
        with self.assertRaises(ValueError):
            tc.parse_rate("12Mbps")

    # ---- works with M5 -------------------------------------------------

    def test_m5_controller_drives_real_enforcer(self):
        """M5's AdaptiveController lends and restores through our update_class."""
        from controller.adaptive import AdaptiveController
        policy = {**POLICY, "adaptive": {"active_threshold_mbps": 0.2, "idle_cycles_before_lend": 3}}
        tc.apply_policy(policy)
        ctl = AdaptiveController(policy, tc.update_class, log=lambda *a, **k: None)
        for _ in range(4):
            ctl.step({"realtime": 0.0, "bulk": 11.0})
        self.assertEqual(tc.current_ceilings()["bulk"], 20.0)
        ctl.step({"realtime": 2.0, "bulk": 11.0})
        self.assertEqual(tc.current_ceilings()["bulk"], 12.0)


def _real_tc_possible():
    return os.geteuid() == 0 and shutil.which("tc") and shutil.which("ip")


@unittest.skipUnless(_real_tc_possible(), "needs root and iproute2 (run in the lab VM)")
class RealTcTest(unittest.TestCase):
    """Builds the real tree on a veth inside a throwaway namespace."""

    def setUp(self):
        self.ns = "m3test-" + uuid.uuid4().hex[:6]
        subprocess.run(["ip", "netns", "add", self.ns], check=True)
        self.addCleanup(subprocess.run, ["ip", "netns", "del", self.ns])
        self.sh(["ip", "link", "add", "name", "v-lan-gw", "type", "veth", "peer", "name", "v-peer"])
        self.sh(["ip", "link", "set", "dev", "v-lan-gw", "up"])
        tc._reset_state()
        self.addCleanup(tc._reset_state)
        # Run tc inside our namespace instead of the current one.
        real_run = subprocess.run

        def in_ns(cmd, *a, **k):
            if cmd and cmd[0] in ("tc", "nft"):
                cmd = ["ip", "netns", "exec", self.ns] + list(cmd)
            return real_run(cmd, *a, **k)
        patcher = mock.patch.object(tc.subprocess, "run", in_ns)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sh(self, args):
        return subprocess.run(["ip", "netns", "exec", self.ns] + args,
                              capture_output=True, text=True, check=True).stdout

    def test_full_cycle(self):
        with mock.patch("builtins.print"):
            tc.apply_policy(POLICY)              # uses fw + fq_codel, or the fallback
        classes = self.sh(["tc", "class", "show", "dev", "v-lan-gw"])
        # HTB hides prio on inner classes once they have children (prio only acts on
        # leaves), which is why every leaf repeats its class's prio.
        self.assertIn("class htb 1:20 parent 1:1 rate 2Mbit ceil 12Mbit", classes)
        self.assertIn("class htb 1:201 parent 1:20 leaf 201: prio 3 rate 667Kbit", classes)
        self.assertIn("class htb 1:102 parent 1:10", classes)
        filters = self.sh(["tc", "filter", "show", "dev", "v-lan-gw"])
        if tc.FEATURES["filter"] == "fw":
            self.assertIn("handle 0x203 classid 1:203", filters)
        else:
            table = subprocess.run(["ip", "netns", "exec", self.ns, "nft", "list", "table",
                                    "ip", "m3_classify"], capture_output=True, text=True).stdout
            self.assertIn("meta mark 0x00000203 meta priority set 1:203", table)

        tc.update_class("bulk", 2, 20)
        self.assertIn("1:20 parent 1:1 rate 2Mbit ceil 20Mbit",
                      self.sh(["tc", "class", "show", "dev", "v-lan-gw"]))
        stats = tc.get_tc_stats()
        self.assertEqual(stats["bulk"]["ceil_mbps"], 20.0)
        self.assertIn("10.0.0.4", stats["bulk"]["clients"])

        tc.apply_policy(POLICY)                                   # rebuild over existing tree
        self.assertIn("ceil 12Mbit", self.sh(["tc", "class", "show", "dev", "v-lan-gw"]))

        tc.cleanup()
        tc.cleanup()
        self.assertNotIn("htb", self.sh(["tc", "qdisc", "show", "dev", "v-lan-gw"]))


if __name__ == "__main__":
    unittest.main()
