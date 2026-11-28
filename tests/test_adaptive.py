"""
Unit tests for the adaptive state machine, using simulated traffic values.
No root, no tc, no nft. Run:  python3 -m unittest discover -s tests -v
"""

import copy
import unittest

from controller.adaptive import LENT, NORMAL, AdaptiveController

POLICY = {
    "total_mbps": 20,
    "poll_seconds": 2,
    "classes": {
        "realtime": {"priority": 1, "min_mbps": 6, "max_mbps": 20},
        "bulk": {"priority": 3, "min_mbps": 2, "max_mbps": 20, "normal_max_mbps": 12},
    },
    "adaptive": {"active_threshold_mbps": 0.2, "idle_cycles_before_lend": 3},
}

IDLE = {"realtime": 0.0, "bulk": 11.8, "default": 0.0}
CALL = {"realtime": 2.0, "bulk": 11.8, "default": 0.0}


class FakeTc:
    """Records update_class() calls instead of running tc. Can be told to fail."""
    def __init__(self):
        self.calls = []
        self.fail_next = 0

    def update_class(self, name, min_mbps, max_mbps):
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError("tc: RTNETLINK answers: Invalid argument")
        self.calls.append((name, min_mbps, max_mbps))


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.tc = FakeTc()
        self.events = []
        self.ctl = AdaptiveController(copy.deepcopy(POLICY), self.tc.update_class,
                                      log=self.record)

    def record(self, msg, old_mode=None, new_mode=None, level="INFO"):
        self.events.append((level, old_mode, new_mode, msg))

    def run_samples(self, samples):
        """Feed a list of usage dicts; return the mode after each one."""
        return [self.ctl.step(s) for s in samples]

    def warm_up(self):
        self.ctl.step({"realtime": 0.0, "bulk": 0.0, "default": 0.0})   # M4's first sample

    # --- first measurement --------------------------------------------

    def test_first_sample_is_ignored(self):
        self.ctl.step(IDLE)
        self.assertEqual(self.ctl.idle_count, 0)
        self.assertEqual(self.ctl.mode, NORMAL)

    def test_first_sample_does_not_make_us_lend_early(self):
        # warm-up + 2 idle cycles must NOT lend (needs 3 real idle cycles)
        modes = self.run_samples([IDLE, IDLE, IDLE])
        self.assertEqual(modes, [NORMAL, NORMAL, NORMAL])
        self.assertEqual(self.tc.calls, [])

    # --- NORMAL -> LENT -----------------------------------------------

    def test_lends_exactly_after_idle_cycles(self):
        self.warm_up()
        modes = self.run_samples([IDLE, IDLE, IDLE])
        self.assertEqual(modes, [NORMAL, NORMAL, LENT])
        self.assertEqual(self.tc.calls, [("bulk", 2, 20)])
        self.assertEqual(self.ctl.bulk_ceiling(), 20)

    def test_idle_threshold_from_policy(self):
        policy = copy.deepcopy(POLICY)
        policy["adaptive"]["idle_cycles_before_lend"] = 5
        self.ctl.reset(policy)
        self.warm_up()
        modes = self.run_samples([IDLE] * 5)
        self.assertEqual(modes, [NORMAL] * 4 + [LENT])

    def test_short_call_blip_restarts_the_count(self):
        self.warm_up()
        modes = self.run_samples([IDLE, IDLE, CALL, IDLE, IDLE, IDLE])
        self.assertEqual(modes, [NORMAL, NORMAL, NORMAL, NORMAL, NORMAL, LENT])

    def test_value_equal_to_threshold_counts_as_idle(self):
        self.warm_up()
        at_threshold = {"realtime": 0.2, "bulk": 11.0}
        modes = self.run_samples([at_threshold] * 3)
        self.assertEqual(modes[-1], LENT)

    def test_no_lending_while_call_runs(self):
        self.warm_up()
        self.run_samples([CALL] * 10)
        self.assertEqual(self.ctl.mode, NORMAL)
        self.assertEqual(self.tc.calls, [])

    # --- LENT -> NORMAL -----------------------------------------------

    def test_restores_in_first_active_cycle(self):
        self.warm_up()
        self.run_samples([IDLE, IDLE, IDLE])
        self.assertEqual(self.ctl.step(CALL), NORMAL)
        self.assertEqual(self.tc.calls, [("bulk", 2, 20), ("bulk", 2, 12)])
        self.assertEqual(self.ctl.bulk_ceiling(), 12)

    def test_no_repeated_updates_while_staying_in_a_state(self):
        self.warm_up()
        self.run_samples([IDLE] * 10)       # lends once, then stays LENT
        self.run_samples([CALL] * 10)       # restores once, then stays NORMAL
        self.assertEqual(len(self.tc.calls), 2)

    def test_full_call_story(self):
        """Call off -> lend, call on -> restore, call off -> lend again."""
        self.warm_up()
        modes = self.run_samples([IDLE] * 3 + [CALL] * 2 + [IDLE] * 3)
        self.assertEqual(modes, [NORMAL, NORMAL, LENT, NORMAL, NORMAL, NORMAL, NORMAL, LENT])
        transitions = [(e[1], e[2]) for e in self.events if e[1]]
        self.assertEqual(transitions, [(NORMAL, LENT), (LENT, NORMAL), (NORMAL, LENT)])

    # --- errors -------------------------------------------------------

    def test_failed_lend_stays_normal_and_retries(self):
        self.warm_up()
        self.tc.fail_next = 1
        modes = self.run_samples([IDLE, IDLE, IDLE, IDLE])
        self.assertEqual(modes, [NORMAL, NORMAL, NORMAL, LENT])   # retried next cycle
        self.assertTrue(any(e[0] == "ERROR" for e in self.events))

    def test_failed_restore_stays_lent_and_retries(self):
        self.warm_up()
        self.run_samples([IDLE] * 3)
        self.tc.fail_next = 1
        self.assertEqual(self.ctl.step(CALL), LENT)    # tc refused
        self.assertEqual(self.ctl.step(CALL), NORMAL)  # retried and worked
        self.assertEqual(self.tc.calls[-1], ("bulk", 2, 12))

    def test_bad_usage_values_change_nothing(self):
        self.warm_up()
        self.run_samples([IDLE, IDLE])
        for bad in [None, {}, {"bulk": 5}, {"realtime": None}, {"realtime": "2"},
                    {"realtime": -1}, {"realtime": float("nan")}, {"realtime": True}]:
            self.assertEqual(self.ctl.step(bad), NORMAL)
        self.assertEqual(self.ctl.idle_count, 2)       # bad cycles were not counted
        self.assertEqual(self.ctl.step(IDLE), LENT)    # the next good idle cycle still counts

    # --- policy reload ------------------------------------------------

    def test_reset_returns_to_normal_without_calling_tc(self):
        self.warm_up()
        self.run_samples([IDLE] * 3)
        self.assertEqual(self.ctl.mode, LENT)
        calls_before = len(self.tc.calls)
        self.ctl.reset(copy.deepcopy(POLICY))
        self.assertEqual(self.ctl.mode, NORMAL)
        self.assertEqual(self.ctl.idle_count, 0)
        self.assertEqual(len(self.tc.calls), calls_before)  # apply_policy already reset tc

    def test_reset_uses_new_values_and_ignores_first_sample_again(self):
        policy = copy.deepcopy(POLICY)
        policy["classes"]["bulk"]["normal_max_mbps"] = 8
        policy["classes"]["bulk"]["max_mbps"] = 18
        policy["adaptive"]["idle_cycles_before_lend"] = 2
        self.ctl.reset(policy)
        modes = self.run_samples([IDLE, IDLE, IDLE])   # first one is the warm-up
        self.assertEqual(modes, [NORMAL, NORMAL, LENT])
        self.assertEqual(self.tc.calls, [("bulk", 2, 18)])
        self.ctl.step(CALL)
        self.assertEqual(self.tc.calls[-1], ("bulk", 2, 8))

    def test_missing_normal_max_means_nothing_to_lend(self):
        policy = copy.deepcopy(POLICY)
        del policy["classes"]["bulk"]["normal_max_mbps"]   # normal_max = max = 20
        self.ctl.reset(policy)
        self.run_samples([IDLE] * 10)
        self.assertEqual(self.ctl.mode, NORMAL)
        self.assertEqual(self.tc.calls, [])

    def test_missing_adaptive_section_uses_defaults(self):
        policy = copy.deepcopy(POLICY)
        del policy["adaptive"]
        self.ctl.reset(policy)
        self.assertEqual(self.ctl.threshold, 0.2)
        self.assertEqual(self.ctl.idle_cycles_needed, 3)


if __name__ == "__main__":
    unittest.main()
