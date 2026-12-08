"""
Tests for M2's policy engine and dashboard (policy/, dashboard/). No root needed.

Team Guide, M2: "Tests: at least 10 good and bad YAML files", "bad YAML never
crashes anything", "editing the file reloads in about 1 s".
"""

import json
import shutil
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path

from policy import watcher
from policy.loader import PolicyError, load_policy

REPO = Path(__file__).resolve().parent.parent

GOOD = """\
interface: v-lan-gw
total_mbps: 20
poll_seconds: 2
classes:
  realtime: {priority: 1, min_mbps: 6, max_mbps: 20}
  bulk:     {priority: 3, min_mbps: 2, max_mbps: 20, normal_max_mbps: 12}
clients:
  - {ip: 10.0.0.2, limit_mbps: 10}
  - {ip: 10.0.0.3, limit_mbps: 10}
  - {ip: 10.0.0.4, limit_mbps: 10}
rules:
  - {class: realtime, proto: udp, port: 5202}
  - {class: bulk,     proto: tcp, port: 5201}
adaptive:
  active_threshold_mbps: 0.2
  idle_cycles_before_lend: 3
"""


class PolicyFileTest(unittest.TestCase):
    """Writes small YAML files to a temp folder and loads them with load_policy."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def write(self, text, name="policy.yaml"):
        p = self.dir / name
        p.write_text(text)
        return p

    def load(self, text):
        return load_policy(self.write(text))

    def bad(self, text, expect):
        """The file must be rejected with a PolicyError whose message contains `expect`."""
        with self.assertRaises(PolicyError) as ctx:
            self.load(text)
        self.assertIn(expect, str(ctx.exception))

    def edit(self, old, new):
        self.assertIn(old, GOOD)
        return GOOD.replace(old, new)


class GoodFiles(PolicyFileTest):
    def test_01_team_guide_policy_loads(self):
        p = self.load(GOOD)
        self.assertEqual(p["total_mbps"], 20.0)
        self.assertEqual(list(p["classes"]), ["realtime", "bulk"])
        self.assertEqual(len(p["clients"]), 3)

    def test_02_repo_policy_and_s5_policies_load(self):
        for f in ["policy.yaml", "testbed/policies/s5_static12.yaml",
                  "testbed/policies/s5_static20.yaml", "testbed/policies/s5_adaptive.yaml"]:
            with self.subTest(file=f):
                self.assertIn("classes", load_policy(REPO / f))

    def test_03_derived_numbering(self):
        """Team Guide 4.3: class 1:c0, leaf 1:cnn, mark 0xcnn, always hex."""
        p = self.load(GOOD)
        self.assertEqual(p["classes"]["realtime"]["class_id"], "1:10")
        self.assertEqual(p["classes"]["bulk"]["class_id"], "1:20")
        c2 = p["clients"][1]
        self.assertEqual(c2["client_num_str"], "02")
        self.assertEqual(c2["marks"]["realtime"], {"leaf_id": "1:102", "mark": "0x102", "mark_int": 0x102})
        self.assertEqual(c2["marks"]["bulk"]["mark"], "0x202")

    def test_04_missing_normal_max_equals_max(self):
        p = self.load(self.edit("max_mbps: 20, normal_max_mbps: 12", "max_mbps: 15"))
        self.assertEqual(p["classes"]["bulk"]["normal_max_mbps"], 15.0)

    def test_05_defaults_filled(self):
        text = "\n".join(ln for ln in GOOD.splitlines()
                         if not ln.startswith(("interface", "poll_seconds", "adaptive", "  active", "  idle")))
        p = self.load(text)
        self.assertEqual(p["interface"], "v-lan-gw")
        self.assertEqual(p["poll_seconds"], 2.0)
        self.assertEqual(p["adaptive"], {"active_threshold_mbps": 0.2, "idle_cycles_before_lend": 3})

    def test_06_rule_with_ip_only_and_proto_case(self):
        text = GOOD.replace("adaptive:", "  - {class: bulk, ip: 192.168.100.9}\nadaptive:")
        text = text.replace("proto: udp", "proto: UDP")
        p = self.load(text)
        self.assertEqual(p["rules"][0]["proto"], "udp")
        self.assertEqual(p["rules"][2], {"class": "bulk", "proto": "any", "ip": "192.168.100.9"})

    def test_07_unknown_key_only_warns(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            p = self.load(GOOD + "colour: blue\n")
        self.assertNotIn("colour", p)
        self.assertTrue(any("colour" in str(w.message) for w in caught))


class BadFiles(PolicyFileTest):
    def test_10_missing_file(self):
        with self.assertRaises(PolicyError) as ctx:
            load_policy(self.dir / "nope.yaml")
        self.assertIn("not found", str(ctx.exception))

    def test_11_empty_file(self):
        self.bad("   \n", "empty")

    def test_12_yaml_syntax_error(self):
        self.bad(self.edit("total_mbps: 20", "total_mbps: [twenty"), "YAML syntax error")

    def test_13_not_a_mapping(self):
        self.bad("- just\n- a list\n", "mapping")

    def test_14_total_missing_or_not_positive(self):
        self.bad(self.edit("total_mbps: 20\n", ""), "total_mbps")
        self.bad(self.edit("total_mbps: 20", "total_mbps: 0"), "total_mbps")
        self.bad(self.edit("total_mbps: 20", "total_mbps: true"), "total_mbps")

    def test_15_min_above_normal_max(self):
        self.bad(self.edit("min_mbps: 2, max_mbps: 20, normal_max_mbps: 12",
                           "min_mbps: 13, max_mbps: 20, normal_max_mbps: 12"), "normal_max_mbps")

    def test_16_max_above_total(self):
        self.bad(self.edit("min_mbps: 6, max_mbps: 20", "min_mbps: 6, max_mbps: 25"), "total_mbps")

    def test_17_sum_of_minimums_above_total(self):
        self.bad(self.edit("min_mbps: 6, max_mbps: 20", "min_mbps: 19, max_mbps: 20"),
                 "Sum of class minimums")

    def test_18_class_called_default(self):
        self.bad(self.edit("  bulk:", "  default:"), "built-in")

    def test_19_bad_priority(self):
        self.bad(self.edit("priority: 1", "priority: 0"), "priority")
        self.bad(self.edit("priority: 1", "priority: high"), "priority")

    def test_20_invalid_and_duplicate_ip(self):
        self.bad(self.edit("ip: 10.0.0.3", "ip: 10.0.0.300"), "invalid IPv4")
        self.bad(self.edit("ip: 10.0.0.3", "ip: 10.0.0.2"), "Duplicate")

    def test_21_client_limit_above_total(self):
        self.bad(self.edit("{ip: 10.0.0.4, limit_mbps: 10}", "{ip: 10.0.0.4, limit_mbps: 30}"), "cannot exceed")

    def test_22_rule_unknown_class(self):
        self.bad(self.edit("{class: bulk,     proto: tcp", "{class: video,    proto: tcp"), "unknown or missing class")

    def test_23_rule_bad_proto_or_port(self):
        self.bad(self.edit("proto: tcp", "proto: icmp"), "invalid proto")
        self.bad(self.edit("port: 5201", "port: 70000"), "port")

    def test_24_rule_needs_ip_or_port(self):
        self.bad(self.edit("  - {class: bulk,     proto: tcp, port: 5201}", "  - {class: bulk, proto: tcp}"),
                 "at least one of 'ip' or 'port'")

    def test_25_bad_adaptive_values(self):
        self.bad(self.edit("idle_cycles_before_lend: 3", "idle_cycles_before_lend: 0"), "idle_cycles_before_lend")
        self.bad(self.edit("active_threshold_mbps: 0.2", "active_threshold_mbps: -1"), "active_threshold_mbps")

    def test_26_no_clients(self):
        text = GOOD.split("clients:")[0] + "clients: []\n" + "rules:" + GOOD.split("rules:")[1]
        self.bad(text, "clients")


class WatcherTest(PolicyFileTest):
    """watch_policy: valid edits call on_change; invalid ones keep the old policy."""

    def setUp(self):
        super().setUp()
        watcher.set_last_policy_error(None)
        self.addCleanup(watcher.set_last_policy_error, None)
        self.path = self.write(GOOD)
        self.changes, self.errors = [], []
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=watcher.watch_policy,
            args=(self.path, self.changes.append),
            kwargs={"on_error": self.errors.append, "poll_interval": 0.05, "stop_event": self.stop},
            daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.stop.set)
        time.sleep(0.15)                       # watcher has read the first mtime

    def save(self, text):
        self.path.write_text(text)
        st = self.path.stat()
        # make sure the modification time really changes even on coarse clocks
        import os
        os.utime(self.path, (st.st_atime, st.st_mtime + 1))

    def wait_for(self, cond, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_30_valid_edit_reloads(self):
        self.save(self.edit("normal_max_mbps: 12", "normal_max_mbps: 10"))
        self.assertTrue(self.wait_for(lambda: self.changes))
        self.assertEqual(self.changes[-1]["classes"]["bulk"]["normal_max_mbps"], 10.0)
        self.assertIsNone(watcher.get_last_policy_error())

    def test_31_invalid_edit_keeps_old_policy_and_sets_error(self):
        self.save("total_mbps: [twenty\n")
        self.assertTrue(self.wait_for(lambda: self.errors))
        self.assertEqual(self.changes, [])                     # on_change NOT called
        self.assertIn("YAML", watcher.get_last_policy_error())
        self.assertTrue(self.thread.is_alive())                # watcher did not die
        self.save(GOOD)                                         # fixing it clears the error
        self.assertTrue(self.wait_for(lambda: self.changes))
        self.assertIsNone(watcher.get_last_policy_error())

    def test_32_unchanged_file_does_nothing(self):
        time.sleep(0.4)
        self.assertEqual(self.changes, [])
        self.assertEqual(self.errors, [])


class DashboardTest(unittest.TestCase):
    """dashboard/app.py: the page and the two JSON endpoints."""

    @classmethod
    def setUpClass(cls):
        try:
            import importlib
            dash = importlib.import_module("dashboard.app")   # the package exports the Flask object as "app"
        except ImportError as err:            # flask not installed
            raise unittest.SkipTest(f"flask not available: {err}")
        cls.dash = dash

    def setUp(self):
        import shared_state
        shared_state.reset()
        self.addCleanup(shared_state.reset)
        watcher.set_last_policy_error(None)
        self.addCleanup(watcher.set_last_policy_error, None)
        self.dash.bind_shared_state(shared_state, policy_path=REPO / "policy.yaml")
        self.client = self.dash.app.test_client()

    def test_40_page_served(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"<html", r.data.lower())

    def test_41_state_comes_from_shared_state(self):
        import shared_state
        shared_state.update(mode="LENT", total_mbps=20,
                            clients={"10.0.0.2": {"mbps": 9.7, "limit_mbps": 10}})
        d = self.client.get("/api/state").get_json()
        self.assertEqual(d["mode"], "LENT")
        self.assertEqual(d["clients"]["10.0.0.2"]["mbps"], 9.7)
        self.assertIn("policy_error", d)

    def test_42_policy_error_shown(self):
        watcher.set_last_policy_error("YAML syntax error in 'policy.yaml'")
        d = self.client.get("/api/state").get_json()
        self.assertIn("YAML syntax error", d["policy_error"])

    def test_43_active_policy_endpoint(self):
        d = self.client.get("/api/policy").get_json()
        self.assertEqual(d["policy"]["total_mbps"], 20.0)
        json.dumps(d)                                           # plain JSON


if __name__ == "__main__":
    unittest.main()
