"""Tests for shared_state.py. Run:  python3 -m unittest discover -s tests -v"""

import threading
import unittest

import shared_state


class SharedStateTests(unittest.TestCase):
    def setUp(self):
        shared_state.reset()

    def test_starts_with_contract_keys(self):
        snap = shared_state.snapshot()
        for key in ("time", "mode", "total_mbps", "clients", "classes", "events", "policy_error"):
            self.assertIn(key, snap)
        self.assertEqual(snap["mode"], "NORMAL")

    def test_update_and_snapshot(self):
        shared_state.update(mode="LENT", total_mbps=20)
        snap = shared_state.snapshot()
        self.assertEqual(snap["mode"], "LENT")
        self.assertEqual(snap["total_mbps"], 20)

    def test_snapshot_is_a_copy(self):
        shared_state.update(classes={"bulk": {"ceil": 12}})
        snap = shared_state.snapshot()
        snap["classes"]["bulk"]["ceil"] = 999          # dashboard messes with its copy
        self.assertEqual(shared_state.snapshot()["classes"]["bulk"]["ceil"], 12)

    def test_update_copies_its_input(self):
        classes = {"bulk": {"ceil": 12}}
        shared_state.update(classes=classes)
        classes["bulk"]["ceil"] = 20                    # caller changes its dict later
        self.assertEqual(shared_state.snapshot()["classes"]["bulk"]["ceil"], 12)

    def test_events_are_trimmed(self):
        for i in range(10):
            shared_state.add_event({"t": i, "msg": str(i)}, max_events=4)
        events = shared_state.snapshot()["events"]
        self.assertEqual([e["t"] for e in events], [6, 7, 8, 9])

    def test_many_threads(self):
        """8 threads x 200 events; with the lock none may be lost."""
        def writer():
            for i in range(200):
                shared_state.add_event({"t": i, "msg": "x"}, max_events=10_000)
                shared_state.snapshot()
        threads = [threading.Thread(target=writer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(shared_state.snapshot()["events"]), 1600)


if __name__ == "__main__":
    unittest.main()
