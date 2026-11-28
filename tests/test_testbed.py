"""
tests/test_testbed.py  -  M1 unit tests (no root, no lab needed).

    python3 -m unittest discover -s tests -v

They check the parts that do not need namespaces: input checks, the iperf3 and
ping parsers, scenario validation and the summary maths. The sample lines are
copied from real iperf3 3.16 / iputils ping output.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "testbed"))

import run_scenario as rs  # noqa: E402
import traffic  # noqa: E402


class TestInputChecks(unittest.TestCase):
    def test_clients(self):
        for c in ("c1", "c2", "c3"):
            self.assertEqual(traffic.check_client(c), c)
        for bad in ("c4", "gw", "", None):
            with self.assertRaises(traffic.TrafficError):
                traffic.check_client(bad)

    def test_secs(self):
        self.assertEqual(traffic.check_secs(10), 10)
        self.assertEqual(traffic.check_secs("10"), 10)
        self.assertEqual(traffic.check_secs(10.0), 10)
        for bad in (0, -5, 3601, 2.5, "abc", None, True):
            with self.assertRaises(traffic.TrafficError):
                traffic.check_secs(bad)


class TestParsers(unittest.TestCase):
    def test_tcp_interval(self):
        iv = traffic.parse_iperf_line("[  5]   2.00-3.00   sec   498 MBytes  4.18 Gbits/sec                  ")
        self.assertAlmostEqual(iv["mbps"], 4180.0)
        self.assertEqual((iv["start"], iv["end"]), (2.0, 3.0))
        self.assertNotIn("jitter_ms", iv)

    def test_udp_interval(self):
        iv = traffic.parse_iperf_line("[  5]   2.00-3.00   sec   243 KBytes  1.99 Mbits/sec  0.015 ms  3/172 (1.7%)  ")
        self.assertAlmostEqual(iv["mbps"], 1.99)
        self.assertAlmostEqual(iv["jitter_ms"], 0.015)
        self.assertEqual((iv["lost"], iv["total"]), (3, 172))
        self.assertAlmostEqual(iv["loss_pct"], 100 * 3 / 172)

    def test_summary_lines_ignored(self):
        self.assertIsNone(traffic.parse_iperf_line(
            "[  5]   0.00-3.00   sec  1.38 GBytes  3.94 Gbits/sec    0             sender"))
        self.assertIsNone(traffic.parse_iperf_line(
            "[  5]   0.00-3.00   sec   732 KBytes  2.00 Mbits/sec  0.015 ms  0/518 (0%)  receiver"))
        self.assertIsNone(traffic.parse_iperf_line("Connecting to host 192.168.100.2, port 5201"))

    def test_kbits(self):
        iv = traffic.parse_iperf_line("[  5]   0.00-1.00   sec  62.5 KBytes   512 Kbits/sec")
        self.assertAlmostEqual(iv["mbps"], 0.512)

    def test_ping(self):
        self.assertEqual(traffic.parse_ping_line(
            "64 bytes from 192.168.100.2: icmp_seq=7 ttl=63 time=341 ms"), (7, 341.0))
        self.assertIsNone(traffic.parse_ping_line("PING 192.168.100.2 (192.168.100.2) 56(84) bytes of data."))
        self.assertEqual(traffic.parse_ping_summary(
            "295 packets transmitted, 290 received, 1.69492% packet loss, time 58801ms"), (295, 290, 1.69492))


class TestScenarios(unittest.TestCase):
    def test_builtin_scenarios_valid(self):
        for name, sc in rs.SCENARIOS.items():
            rs.validate_scenario(name, sc)

    def test_bad_scenarios(self):
        good = {"mode": "baseline", "duration": 20, "flows": [("bulk", "c1", 1, 10)]}
        bad = [
            dict(good, mode="fast"),
            dict(good, duration=0),
            dict(good, flows=[("video", "c1", 1, 10)]),
            dict(good, flows=[("bulk", "c1", 0, 10)]),          # must start >= 1
            dict(good, flows=[("bulk", "c1", 15, 10)]),         # ends after duration
            dict(good, flows=[("bulk", "c1", 1, 10), ("bulk", "c1", 5, 5)]),   # overlap
            dict(good, flows=[("call", "c1", 1, 10), ("call", "c2", 5, 5)]),   # one call server
        ]
        for sc in bad:
            with self.assertRaises((rs.ScenarioError, traffic.TrafficError), msg=str(sc)):
                rs.validate_scenario("t", sc)

    def test_active_flows(self):
        flows = [("bulk", "c1", 5, 10), ("call", "c2", 8, 2)]
        self.assertEqual(rs.active_flows(flows, 5), [])          # row 5 = second 4..5
        self.assertEqual(rs.active_flows(flows, 6), ["bulk-c1"])
        self.assertEqual(rs.active_flows(flows, 9), ["bulk-c1", "call-c2"])
        self.assertEqual(rs.active_flows(flows, 16), [])

    def test_ping_phase(self):
        flows = [("ping", "c2", 1, 50), ("bulk", "c1", 10, 20)]
        self.assertEqual(rs.ping_phase(flows, 5.0), "idle")
        self.assertEqual(rs.ping_phase(flows, 15.0), "loaded")
        self.assertEqual(rs.ping_phase(flows, 31.0), "drain")
        self.assertEqual(rs.ping_phase(flows, 40.0), "idle")


class TestSummary(unittest.TestCase):
    def row(self, t, c1, rtt, active, jitter="", loss=""):
        r = {k: "" for k in rs.CSV_FIELDS}
        r.update(time_s=str(t), scenario="x", mode="baseline", c1_mbps=str(c1), c2_mbps="0",
                 c3_mbps="0", ping_rtt_ms=str(rtt), active=active,
                 call_jitter_ms=jitter, call_loss_pct=loss)
        return r

    def test_summary_from_rows(self):
        rows = [self.row(1, 0, 1, "ping-c2"),
                self.row(2, 20, 300, "ping-c2 bulk-c1"),
                self.row(3, 18, 400, "ping-c2 bulk-c1 call-c2", "1.0", "2.0")]
        s = rs.summarize(rows)
        self.assertEqual(s["c1_bulk_avg_mbps"], 19.0)
        self.assertEqual(s["rtt_idle_avg_ms"], 1.0)
        self.assertEqual(s["rtt_loaded_avg_ms"], 350.0)
        self.assertEqual(s["call_loss_avg_pct"], 2.0)
        self.assertIsNone(s["c2_bulk_avg_mbps"])

    def test_summary_with_raw_pings(self):
        samples = [(1.0, "idle"), (300.0, "loaded"), (500.0, "loaded"), (200.0, "drain")]
        s = rs.summarize([self.row(1, 0, 1, "ping-c2")], samples)
        self.assertEqual(s["rtt_loaded_avg_ms"], 400.0)
        self.assertEqual(s["rtt_idle_avg_ms"], 1.0)

    def test_percentile(self):
        self.assertEqual(rs.percentile(list(range(1, 101)), 95), 95)
        self.assertEqual(rs.percentile([7], 95), 7)
        self.assertIsNone(rs.percentile([], 95))


class TestM5Decisions(unittest.TestCase):
    """Reading M5's decisions.log. Lines are in the exact format M5 writes."""

    LINES = [
        "2026-11-25 22:30:39.004  NORMAL            controller started: mode reset to NORMAL, bulk ceil 12 Mbps",
        "2026-11-25 22:30:45.512  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 12 -> 20 Mbps",
        "2026-11-25 22:31:00.250  LENT -> NORMAL    realtime active (2.00 Mbps): bulk ceil 20 -> 12 Mbps",
        "2026-11-25 22:31:01.000  ERROR NORMAL      control cycle failed: RuntimeError: x",
        "2026-11-25 22:31:39.900  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 12 -> 20 Mbps",
        "not a log line",
    ]

    def epoch(self, stamp):
        import time
        return time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))

    def test_parse_change(self):
        d = rs.parse_decision_line(self.LINES[1])
        self.assertEqual((d["from"], d["to"]), ("NORMAL", "LENT"))
        self.assertAlmostEqual(d["epoch"], self.epoch("2026-11-25 22:30:45") + 0.512, places=3)
        self.assertTrue(d["msg"].startswith("realtime idle 3 cycles"))

    def test_parse_other_lines(self):
        d = rs.parse_decision_line(self.LINES[3])
        self.assertEqual((d["from"], d["to"]), ("", ""))
        self.assertIn("control cycle failed", d["msg"])
        self.assertIsNone(rs.parse_decision_line(self.LINES[5]))

    def test_parse_old_whole_second_format(self):
        d = rs.parse_decision_line("2026-11-25 22:30:45  NORMAL -> LENT    realtime idle 3 cycles")
        self.assertEqual(d["to"], "LENT")
        self.assertEqual(d["epoch"], self.epoch("2026-11-25 22:30:45"))

    def write_log(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "decisions.log")
        with open(path, "w") as f:
            f.write("\n".join(self.LINES) + "\n")
        return path

    def test_read_window_and_start_mode(self):
        t0 = self.epoch("2026-11-25 22:30:50")          # run starts after the first lend
        start_mode, ds = rs.read_decisions(self.write_log(), t0, 90)
        self.assertEqual(start_mode, "LENT")
        self.assertEqual([(d["from"], d["to"]) for d in ds],
                         [("LENT", "NORMAL"), ("", ""), ("NORMAL", "LENT")])
        self.assertAlmostEqual(ds[0]["time_s"], 10.25, places=3)

    def test_missing_log(self):
        self.assertEqual(rs.read_decisions("/nonexistent/decisions.log", 0, 10), ("", []))

    def test_adaptive_timing(self):
        flows = rs.SCENARIOS["adaptive"]["flows"]       # call 30..60
        ds = [{"time_s": 8.0, "from": "NORMAL", "to": "LENT", "msg": ""},
              {"time_s": 31.6, "from": "LENT", "to": "NORMAL", "msg": ""},
              {"time_s": 68.2, "from": "NORMAL", "to": "LENT", "msg": ""}]
        t = rs.adaptive_timing(flows, ds)
        self.assertAlmostEqual(t["restore_s"], 1.6)
        self.assertAlmostEqual(t["lend_after_call_s"], 8.2)

    def test_adaptive_timing_static_policy(self):
        t = rs.adaptive_timing(rs.SCENARIOS["adaptive"]["flows"], [])
        self.assertEqual(t, {"restore_s": None, "lend_after_call_s": None})

    def test_adaptive_scenario_has_two_downloaders(self):
        # one client is capped at 10 by its own leaf, so S4 needs two to see 12 vs 20
        bulk = [c for kind, c, _s, _n in rs.SCENARIOS["adaptive"]["flows"] if kind == "bulk"]
        self.assertEqual(len(bulk), 2)
        self.assertNotIn("c2", bulk)                     # c2 is the call client

    @unittest.skipUnless(__import__("importlib").util.find_spec("yaml"), "PyYAML not installed")
    def test_s5_policies_match_traffic(self):
        import yaml
        pol_dir = os.path.join(os.path.dirname(__file__), "..", "testbed", "policies")
        ceilings = {}
        for name in ("static12", "static20", "adaptive"):
            with open(os.path.join(pol_dir, f"s5_{name}.yaml")) as f:
                p = yaml.safe_load(f)
            bulk = p["classes"]["bulk"]
            ceilings[name] = (bulk["normal_max_mbps"], bulk["max_mbps"])
            self.assertEqual(p["interface"], rs.LAN_IF)
            self.assertEqual([c["ip"] for c in p["clients"]],
                             [traffic.CLIENT_IP[c] for c in traffic.CLIENTS])
            ports = {(r["class"], r["proto"], r["port"]) for r in p["rules"]}
            self.assertEqual(ports, {("realtime", "udp", traffic.PORT_CALL),
                                     ("bulk", "tcp", traffic.PORT_BULK)})
        self.assertEqual(ceilings, {"static12": (12, 12), "static20": (20, 20), "adaptive": (12, 20)})


@unittest.skipUnless(__import__("importlib").util.find_spec("matplotlib"), "matplotlib not installed")
class TestGraphs(unittest.TestCase):
    """Draws charts from a tiny made-up CSV. This tests the plotting code only;
    the numbers are not results."""

    def test_graphs_from_csv(self):
        import csv
        import tempfile
        import graphs
        tmp = tempfile.mkdtemp()
        paths = []
        for name, rtt in (("before", 300), ("after", 1)):
            p = os.path.join(tmp, f"{name}.csv")
            with open(p, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=rs.CSV_FIELDS)
                w.writeheader()
                for t in range(1, 11):
                    r = TestSummary.row(self, t, 10 if t > 2 else 0, rtt, "ping-c2 bulk-c1",
                                        "0.5" if t > 4 else "", "0" if t > 4 else "")
                    r["event"] = "bulk-c1 start" if t == 2 else ""
                    w.writerow(r)
            paths.append(p)
        self.assertEqual(graphs.main(paths + ["--out", tmp]), 0)
        for f in ("before_timeline.png", "after_timeline.png", "comparison.png"):
            self.assertGreater(os.path.getsize(os.path.join(tmp, f)), 1000)

    def test_rejects_wrong_csv(self):
        import tempfile
        import graphs
        p = os.path.join(tempfile.mkdtemp(), "x.csv")
        with open(p, "w") as f:
            f.write("a,b\n1,2\n")
        self.assertEqual(graphs.main([p]), 1)


if __name__ == "__main__":
    unittest.main()
