"""Tests for the presenter console backend (presenter/app.py). No root needed:
the network is never touched; policy writes go to a temporary file."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from presenter import app as P
except ImportError as err:            # flask missing
    P = None
    IMPORT_ERROR = err

REPO = Path(__file__).resolve().parent.parent


@unittest.skipIf(P is None, "flask not installed")
class PresenterApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.policy = self.tmp / "policy.yaml"
        shutil.copy(REPO / "policy.yaml", self.policy)
        for name, value in (("POLICY_FILE", self.policy), ("DECISIONS", self.tmp / "decisions.log"),
                            ("RESULTS", self.tmp / "results"), ("REPO", self.tmp)):
            patcher = mock.patch.object(P, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # pretend there is no lab, so nothing calls ip/tc
        for name in ("lab_exists",):
            patcher = mock.patch.object(P, name, return_value=False)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(P, "root_qdisc", return_value="")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = P.app.test_client()

    def test_page_and_static_files(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        for f in ("app.js", "sim.js", "style.css", "vendor/chart.umd.min.js", "recorded/index.js"):
            self.assertEqual(self.client.get("/" + f).status_code, 200, f)

    def test_live_shape(self):
        d = self.client.get("/api/live").get_json()
        for key in ("sim", "lab", "manager", "link", "mode", "sample", "flows", "events", "notices"):
            self.assertIn(key, d)
        self.assertFalse(d["sim"])
        self.assertEqual(d["link"], "none")

    def test_policy_panel(self):
        text = self.client.get("/api/panel/policy").get_json()["text"]
        self.assertIn("normal_max_mbps: 12", text)

    def test_save_valid_policy(self):
        text = self.policy.read_text().replace("normal_max_mbps: 12", "normal_max_mbps: 10")
        d = self.client.post("/api/policy", json={"text": text}).get_json()
        self.assertTrue(d["ok"])
        self.assertIsNone(d["error"])
        self.assertIn("normal_max_mbps: 10", self.policy.read_text())

    def test_save_invalid_policy_is_written_and_reported(self):
        """S7: the bad file is saved (so M2's watcher shows the banner) and reported."""
        d = self.client.post("/api/policy", json={"text": "total_mbps: [twenty\n"}).get_json()
        self.assertFalse(d["ok"])
        self.assertIn("YAML", d["error"])
        self.assertIn("[twenty", self.policy.read_text())
        bad = self.policy.read_text().replace("total_mbps: [twenty", "total_mbps: -5")
        d = self.client.post("/api/policy", json={"text": "total_mbps: -5\nclasses: {}\n"}).get_json()
        self.assertIn("total_mbps", d["error"])

    def test_actions_without_lab_fail_cleanly(self):
        for body in ({"action": "baseline_on"}, {"action": "manager_start"},
                     {"action": "traffic_start", "kind": "bulk", "client": "c1", "secs": 5}):
            with mock.patch.object(P.os, "geteuid", return_value=0):
                r = self.client.post("/api/action", json=body)
            self.assertEqual(r.status_code, 400, body)
            self.assertIn("lab", r.get_json()["msg"])

    def test_needs_root(self):
        with mock.patch.object(P.os, "geteuid", return_value=1000):
            r = self.client.post("/api/action", json={"action": "lab_setup"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("root", r.get_json()["msg"])

    def test_unknown_action(self):
        r = self.client.post("/api/action", json={"action": "format_disk"})
        self.assertEqual(r.status_code, 400)

    def test_results_listing(self):
        res = self.tmp / "results"
        res.mkdir()
        (res / "managed_summary.json").write_text(json.dumps({"call_jitter_avg_ms": 0.03}))
        (res / "managed_timeline.png").write_bytes(b"\x89PNG")
        d = self.client.get("/api/results").get_json()
        self.assertEqual(d["runs"][0]["name"], "managed")
        self.assertEqual(d["images"], ["managed_timeline.png"])
        self.assertEqual(self.client.get("/results/managed_timeline.png").status_code, 200)

    def test_server_restart_avoided_when_running(self):
        """Starting a second flow must not restart iperf3 servers (that kills running tests)."""
        with mock.patch.object(P, "lab_exists", return_value=True), \
             mock.patch.object(P.traffic, "server_status", return_value={"a": True, "b": True}), \
             mock.patch.object(P.traffic, "start_servers") as start, \
             mock.patch.object(P.traffic, "bulk_download") as bulk, \
             mock.patch.object(P.threading, "Thread"):
            bulk.return_value = mock.Mock(poll=lambda: None)
            P.S.flows.clear()
            P.start_flow("bulk", "c1", 5)
            start.assert_not_called()
            P.S.flows.clear()


if __name__ == "__main__":
    unittest.main()
