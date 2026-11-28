"""
Integration tests for main.py's Manager with fake M2/M3/M4 functions.
They check the wiring (order of calls, reload, errors, cleanup), not real tc/nft.
Run:  python3 -m unittest discover -s tests -v
"""

import copy
import os
import tempfile
import unittest
from types import SimpleNamespace

import main
import shared_state
from controller.adaptive import LENT, NORMAL
from tests.test_adaptive import POLICY


class FakeSystem:
    """Fake M2 + M3 + M4. `script` is the realtime Mbps for each cycle."""
    def __init__(self, script):
        self.script = list(script)
        self.log = []                 # order of calls
        self.tc_calls = []
        self.fail_usage_once = False
        self.fail_apply_policy = False
        self.first = True

    def backends(self):
        return SimpleNamespace(
            load_policy=self.load_policy, watch_policy=lambda path, cb: None,
            apply_policy=self.apply_policy, update_class=self.update_class,
            tc_cleanup=lambda: self.log.append("tc_cleanup"),
            apply_rules=self.apply_rules,
            get_usage=lambda: {"10.0.0.2": 9.7},
            get_class_usage=self.get_class_usage,
            nft_cleanup=lambda: self.log.append("nft_cleanup"),
            dashboard_app=None)

    def load_policy(self, path):
        self.log.append("load_policy")
        return copy.deepcopy(dict(POLICY, clients=[{"ip": "10.0.0.2", "limit_mbps": 10}]))

    def apply_policy(self, policy):
        if self.fail_apply_policy:
            self.fail_apply_policy = False
            raise RuntimeError("tc failed")
        self.log.append("apply_policy")

    def apply_rules(self, policy):
        self.log.append("apply_rules")
        self.first = True             # nft counters reset

    def update_class(self, name, mn, mx):
        self.tc_calls.append((name, mn, mx))

    def get_class_usage(self):
        if self.fail_usage_once:
            self.fail_usage_once = False
            raise RuntimeError("nft -j list failed")
        if self.first:
            self.first = False
            return {"realtime": 0.0, "bulk": 0.0, "default": 0.0}
        realtime = self.script.pop(0) if self.script else 0.0
        return {"realtime": realtime, "bulk": 11.0, "default": 0.0}


class ManagerTests(unittest.TestCase):
    def setUp(self):
        shared_state.reset()
        fd, self.log_path = tempfile.mkstemp(suffix=".log")
        os.close(fd)

    def tearDown(self):
        os.remove(self.log_path)

    def make(self, script):
        fake = FakeSystem(script)
        mgr = main.Manager("policy.yaml", fake.backends(), log_path=self.log_path,
                           poll_override=0, echo=False)
        mgr.start()
        return fake, mgr

    def test_startup_order(self):
        fake, mgr = self.make([])
        self.assertEqual(fake.log, ["load_policy", "apply_policy", "apply_rules"])

    def test_lend_and_restore_through_the_loop(self):
        # warm-up, then 3 idle -> LENT, then call -> NORMAL
        fake, mgr = self.make([0, 0, 0, 2.0])
        mgr.run_loop(max_cycles=4)
        self.assertEqual(shared_state.snapshot()["mode"], LENT)
        self.assertEqual(shared_state.snapshot()["classes"]["bulk"]["ceil"], 20)
        mgr.run_loop(max_cycles=1)
        snap = shared_state.snapshot()
        self.assertEqual(snap["mode"], NORMAL)
        self.assertEqual(snap["classes"]["bulk"]["ceil"], 12)
        self.assertEqual(fake.tc_calls, [("bulk", 2, 20), ("bulk", 2, 12)])

    def test_dashboard_state_shape(self):
        fake, mgr = self.make([0])
        mgr.run_loop(max_cycles=2)
        snap = shared_state.snapshot()
        self.assertEqual(snap["clients"]["10.0.0.2"], {"mbps": 9.7, "limit_mbps": 10})
        self.assertEqual(snap["classes"]["bulk"], {"mbps": 11.0, "min": 2, "ceil": 12})
        self.assertEqual(snap["classes"]["realtime"]["ceil"], 20)
        self.assertEqual(snap["total_mbps"], 20)
        self.assertTrue(snap["events"])

    def test_failed_cycle_does_not_stop_loop(self):
        fake, mgr = self.make([0, 0, 0])
        fake.fail_usage_once = True
        mgr.run_loop(max_cycles=5)      # 1 failed + warm-up + 3 idle
        self.assertEqual(mgr.cycle_errors, 1)
        self.assertEqual(mgr.controller.mode, LENT)
        with open(self.log_path) as f:
            self.assertIn("control cycle failed", f.read())

    def test_policy_reload_resets_to_normal(self):
        fake, mgr = self.make([0, 0, 0])
        mgr.run_loop(max_cycles=4)
        self.assertEqual(mgr.controller.mode, LENT)
        new_policy = fake.load_policy("policy.yaml")
        new_policy["classes"]["bulk"]["normal_max_mbps"] = 10
        mgr.on_policy_change(new_policy)
        self.assertEqual(mgr.controller.mode, NORMAL)
        self.assertEqual(mgr.controller.bulk_normal_max, 10)
        self.assertEqual(fake.log[-2:], ["apply_policy", "apply_rules"])
        self.assertIsNone(shared_state.snapshot()["policy_error"])

    def test_policy_that_fails_to_apply_keeps_old_policy(self):
        fake, mgr = self.make([])
        old = mgr.policy
        bad = copy.deepcopy(old)
        bad["classes"]["bulk"]["normal_max_mbps"] = 5
        fake.fail_apply_policy = True
        mgr.on_policy_change(bad)
        self.assertIs(mgr.policy, old)
        self.assertEqual(mgr.controller.bulk_normal_max, 12)
        self.assertIn("could not be applied", shared_state.snapshot()["policy_error"])

    def test_apply_rules_returning_false_stops_startup(self):
        """M4's apply_rules returns False (not an exception) when nft fails."""
        fake = FakeSystem([])
        backends = fake.backends()
        backends.apply_rules = lambda policy: False
        mgr = main.Manager("policy.yaml", backends, log_path=self.log_path, echo=False)
        with self.assertRaises(RuntimeError):
            mgr.start()

    def test_reload_with_false_return_rolls_back(self):
        fake, mgr = self.make([])
        old = mgr.policy
        calls = []
        def apply_rules(policy):
            calls.append(policy)
            return len(calls) != 1       # new policy fails, rollback succeeds
        mgr.b.apply_rules = apply_rules
        new = copy.deepcopy(old)
        new["classes"]["bulk"]["normal_max_mbps"] = 5
        mgr.on_policy_change(new)
        self.assertIs(mgr.policy, old)
        self.assertIs(calls[1], old)
        self.assertIn("could not be applied", shared_state.snapshot()["policy_error"])

    def test_cleanup_false_is_logged_as_failure(self):
        fake, mgr = self.make([])
        mgr.b.nft_cleanup = lambda: False
        mgr.cleanup()
        with open(self.log_path) as f:
            text = f.read()
        self.assertIn("M4 nft cleanup failed", text)
        self.assertIn("M3 tc cleanup done", text)

    def test_cleanup_calls_both_modules(self):
        fake, mgr = self.make([])
        mgr.cleanup()
        self.assertEqual(fake.log[-2:], ["nft_cleanup", "tc_cleanup"])

    def test_main_with_mocks_end_to_end(self):
        """Runs main() itself with the mocks/ package (simulated traffic)."""
        code = main.main(["--mock", "--no-dashboard", "--cycles", "24", "--poll", "0",
                          "--log", self.log_path])
        self.assertEqual(code, 0)
        with open(self.log_path) as f:
            text = f.read()
        self.assertIn("NORMAL -> LENT", text)
        self.assertIn("LENT -> NORMAL", text)
        self.assertIn("M3 tc cleanup done", text)


if __name__ == "__main__":
    unittest.main()
