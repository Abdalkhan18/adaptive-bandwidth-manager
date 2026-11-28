#!/usr/bin/env python3
"""
testbed/run_scenario.py  -  M1 scenario runner.

    sudo ./run_scenario.py baseline            # S1: dumb 20 Mbit link
    sudo ./run_scenario.py managed             # S2: same traffic, manager running
    sudo ./run_scenario.py three_clients       # S3
    sudo ./run_scenario.py adaptive --tag static12   # S4 / S5 runs
    ./run_scenario.py --list

Every second it writes one CSV row:
  * throughput per client  - from the byte counter of each client's interface
  * call Mbps/jitter/loss  - from the fake call's own iperf3 report
  * ping RTT               - average of the ping replies that arrived that second
  * events                 - e.g. "call-c2 start"

In managed mode it also reads M5's decisions.log afterwards and writes
<name>_decisions.csv (every NORMAL/LENT change during the run), and puts
"seconds to restore" and "seconds to lend" into the summary (S4/S5).

Modes:
  baseline  puts a plain 20 Mbit tbf qdisc on v-lan-gw (no priorities), then
            removes it at the end.
  managed   leaves tc alone; the bandwidth manager (main.py in gw) must already
            have its HTB tree on v-lan-gw.
"""

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import traffic

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE.parent / "results"
# M5's main.py runs from the repo root and appends its decisions here.
DEFAULT_DECISIONS = HERE.parent / "decisions.log"
LAN_IF = "v-lan-gw"
BASELINE_QDISC = ["tbf", "rate", "20mbit", "burst", "32kb", "latency", "400ms"]
DRAIN_S = 3   # seconds after a download ends that are neither "loaded" nor "idle"

# ------------------------------------------------------------------ scenarios
# Each flow is (kind, client, start_second, length_seconds).
_CALL_TIMELINE = [("ping", "c2", 1, 59), ("bulk", "c1", 5, 50), ("call", "c2", 15, 30)]

SCENARIOS = {
    "baseline": {
        "desc": "S1: dumb 20 Mbit link, 1 bulk download + fake call",
        "mode": "baseline", "duration": 60, "flows": _CALL_TIMELINE,
    },
    "managed": {
        "desc": "S2: manager on, same traffic as baseline",
        "mode": "managed", "duration": 60, "flows": _CALL_TIMELINE,
    },
    "three_clients": {
        "desc": "S3: three clients download at once",
        "mode": "managed", "duration": 40,
        "flows": [("bulk", "c1", 3, 33), ("bulk", "c2", 3, 33), ("bulk", "c3", 3, 33)],
    },
    # Two downloaders on purpose: each client is capped at limit_mbps (10) by its
    # own leaf, so ONE download can never show the bulk ceiling moving from 12 to
    # 20. With c1 + c3 the bulk class gets ~12 in NORMAL and ~20 in LENT.
    "adaptive": {
        "desc": "S4/S5: two downloads all the time; call off, on, off",
        "mode": "managed", "duration": 90,
        "flows": [("ping", "c2", 1, 89), ("bulk", "c1", 2, 86), ("bulk", "c3", 2, 86),
                  ("call", "c2", 30, 30)],
    },
}

CSV_FIELDS = ["time_s", "scenario", "mode", "c1_mbps", "c2_mbps", "c3_mbps", "total_mbps",
              "call_mbps", "call_jitter_ms", "call_loss_pct", "ping_rtt_ms", "ping_replies",
              "active", "event"]


class ScenarioError(Exception):
    pass


def validate_scenario(name, sc):
    """Check a scenario definition before touching the network."""
    if sc.get("mode") not in ("baseline", "managed"):
        raise ScenarioError(f"{name}: mode must be baseline or managed")
    dur = sc.get("duration")
    if not isinstance(dur, int) or not 1 <= dur <= traffic.MAX_SECS:
        raise ScenarioError(f"{name}: duration must be 1..{traffic.MAX_SECS} s")
    busy = {}   # (kind, client) -> list of (start, end); same kind+client must not overlap
    for kind, client, start, secs in sc.get("flows", []):
        if kind not in ("bulk", "call", "ping"):
            raise ScenarioError(f"{name}: unknown flow kind {kind!r}")
        traffic.check_client(client)
        traffic.check_secs(secs)
        if not isinstance(start, int) or start < 1 or start + secs > dur:
            raise ScenarioError(f"{name}: {kind}-{client} must start at >= 1 s and end by {dur} s")
        key = (kind, "any" if kind == "call" else client)   # only one call server exists
        for s, e in busy.get(key, []):
            if start < e and s < start + secs:
                raise ScenarioError(f"{name}: two {kind} flows overlap for {client}")
        busy.setdefault(key, []).append((start, start + secs))


def active_flows(flows, t):
    """Names of the flows running during the second that ends at time t."""
    return [f"{k}-{c}" for k, c, s, n in flows if s < t <= s + n]


# ------------------------------------------------------------------ system helpers
def run(cmd, check=True):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise ScenarioError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
    return r


def lab_exists():
    out = run(["ip", "netns", "list"]).stdout
    names = {line.split()[0] for line in out.splitlines() if line.strip()}
    return {"gw", "sw", "srv", "c1", "c2", "c3"} <= names


def root_qdisc():
    """First line of `tc qdisc show` for the gateway LAN interface."""
    out = run(["ip", "netns", "exec", "gw", "tc", "qdisc", "show", "dev", LAN_IF, "root"]).stdout
    return out.strip().splitlines()[0] if out.strip() else ""


def apply_baseline():
    q = root_qdisc()
    if q.startswith("qdisc htb"):
        raise ScenarioError("an HTB tree is on v-lan-gw (manager running?). Stop main.py first "
                            "or run with --mode managed")
    run(["ip", "netns", "exec", "gw", "tc", "qdisc", "replace", "dev", LAN_IF, "root"] + BASELINE_QDISC)


def remove_baseline():
    # Only delete our own tbf, never someone else's HTB tree.
    if root_qdisc().startswith("qdisc tbf"):
        run(["ip", "netns", "exec", "gw", "tc", "qdisc", "del", "dev", LAN_IF, "root"], check=False)


def rx_bytes(client):
    """Bytes received so far on the client's interface (kernel counter)."""
    r = run(["ip", "netns", "exec", client, "cat", f"/sys/class/net/v-{client}/statistics/rx_bytes"])
    return int(r.stdout.strip())


# ------------------------------------------------------------------ live readers
class FlowReader:
    """Reads one traffic process's output in a background thread."""

    def __init__(self, kind, client, proc, t0):
        self.kind, self.client, self.proc, self.t0 = kind, client, proc, t0
        self.lock = threading.Lock()
        self.intervals = []       # call: parsed iperf3 interval dicts not yet used
        self.pings = []           # ping: (time_s, seq, rtt) all replies
        self.new_pings = []       # ping: replies not yet put in a row
        self.ping_summary = None  # (tx, rx, loss_pct)
        self.errors = []
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        for line in self.proc.stdout:
            now = time.monotonic() - self.t0
            with self.lock:
                if "error" in line.lower() or "unable" in line.lower():
                    self.errors.append(line.strip())
                if self.kind == "ping":
                    reply = traffic.parse_ping_line(line)
                    if reply:
                        self.pings.append((now, reply[0], reply[1]))
                        self.new_pings.append(reply[1])
                    self.ping_summary = traffic.parse_ping_summary(line) or self.ping_summary
                elif self.kind == "call":
                    iv = traffic.parse_iperf_line(line)
                    if iv:
                        self.intervals.append(iv)

    def take(self):
        """Hand over what arrived since the last call (used once per row)."""
        with self.lock:
            iv, self.intervals = self.intervals, []
            pings, self.new_pings = self.new_pings, []
        return iv, pings


def start_flow(kind, client, secs):
    func = {"bulk": traffic.bulk_download, "call": traffic.fake_call, "ping": traffic.ping_probe}[kind]
    return func(client, secs)


# ------------------------------------------------------------------ summary
def _num(v):
    return float(v) if v not in ("", None) else None


def _mean(xs):
    return round(sum(xs) / len(xs), 3) if xs else None


def percentile(xs, p):
    """Nearest-rank percentile (p in 0..100)."""
    if not xs:
        return None
    s = sorted(xs)
    return round(s[max(0, math.ceil(p / 100 * len(s)) - 1)], 3)


def summarize(rows, ping_samples=None):
    """Key numbers for the report from CSV rows (dicts of strings).
    ping_samples: optional list of (rtt_ms, bulk_active) for exact RTT stats;
    without it the per-second averages in the CSV are used."""
    def col(name, cond=lambda r: True):
        return [_num(r[name]) for r in rows if _num(r[name]) is not None and cond(r)]

    def has(r, flow):
        return flow in r["active"].split()

    s = {"scenario": rows[0]["scenario"] if rows else "", "mode": rows[0]["mode"] if rows else "",
         "seconds": len(rows)}
    for c in traffic.CLIENTS:
        s[f"{c}_bulk_avg_mbps"] = _mean(col(f"{c}_mbps", lambda r, c=c: has(r, f"bulk-{c}")))
    s["call_avg_mbps"] = _mean(col("call_mbps"))
    s["call_jitter_avg_ms"] = _mean(col("call_jitter_ms"))
    s["call_loss_avg_pct"] = _mean(col("call_loss_pct"))

    if ping_samples is not None:
        idle = [r for r, phase in ping_samples if phase == "idle"]
        loaded = [r for r, phase in ping_samples if phase == "loaded"]
        s["rtt_source"] = "every ping reply"
    else:
        any_bulk = lambda r: any(f.startswith("bulk-") for f in r["active"].split())
        idle = col("ping_rtt_ms", lambda r: not any_bulk(r))
        loaded = col("ping_rtt_ms", any_bulk)
        s["rtt_source"] = "per-second averages"
    s["rtt_idle_avg_ms"] = _mean(idle)
    s["rtt_loaded_avg_ms"] = _mean(loaded)
    s["rtt_loaded_p95_ms"] = percentile(loaded, 95)
    return s


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def read_ping_samples(path):
    """Raw ping file written next to the CSV -> [(rtt, phase)] or None."""
    if not os.path.exists(path):
        return None
    return [(float(r["rtt_ms"]), r["phase"]) for r in read_csv(path)]


def ping_phase(flows, when):
    """'loaded' while a bulk download runs, 'drain' for DRAIN_S seconds after it
    ends (the queue is still emptying), otherwise 'idle'."""
    phase = "idle"
    for kind, _client, start, secs in flows:
        if kind != "bulk":
            continue
        if start <= when <= start + secs:
            return "loaded"
        if start + secs < when <= start + secs + DRAIN_S:
            phase = "drain"
    return phase


# ------------------------------------------------------------------ M5 decisions
# One line of M5's decisions.log, e.g.
#   2026-11-25 22:30:45.512  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 12 -> 20 Mbps
#   2026-11-25 22:30:39.004  NORMAL            policy reloaded: mode reset to NORMAL, ...
# (older M5 versions wrote whole seconds, without ".512"; both are accepted)
_DECISION_RE = re.compile(
    r"^(?P<stamp>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)\s+"
    r"(?:(?P<old>NORMAL|LENT) -> (?P<new>NORMAL|LENT)\s+)?(?P<msg>.*)$")


def parse_decision_line(line):
    """Return {'epoch', 'from', 'to', 'msg'} for one decisions.log line, else None.
    'from'/'to' are '' when the line is not a mode change."""
    m = _DECISION_RE.match(line.strip())
    if not m:
        return None
    stamp = m["stamp"]
    whole, _, frac = stamp.partition(".")
    epoch = time.mktime(time.strptime(whole, "%Y-%m-%d %H:%M:%S"))   # local time, like M5
    if frac:
        epoch += float("0." + frac)
    return {"epoch": epoch, "from": m["old"] or "", "to": m["new"] or "",
            "msg": " ".join(m["msg"].split())}


def read_decisions(path, t0_wall, duration):
    """Controller decisions made during a run, with time_s relative to its start.
    Returns (mode_at_start, [{'time_s','from','to','msg'}]). mode_at_start is
    'NORMAL'/'LENT' from the last decision before the run, or '' if unknown."""
    if not path or not os.path.exists(path):
        return "", []
    mode_at_start, inside = "", []
    with open(path, errors="replace") as f:
        for line in f:
            d = parse_decision_line(line)
            if d is None:
                continue
            t = d["epoch"] - t0_wall
            if t < 0:
                if d["to"]:
                    mode_at_start = d["to"]
                elif "mode reset to NORMAL" in d["msg"]:
                    mode_at_start = "NORMAL"
            elif t <= duration + 2:
                inside.append({"time_s": round(t, 3), "from": d["from"], "to": d["to"],
                               "msg": d["msg"]})
    return mode_at_start, inside


def adaptive_timing(flows, decisions):
    """S4 numbers from the decisions:
    restore_s          call start -> first LENT->NORMAL after it
    lend_after_call_s  call stop  -> first NORMAL->LENT after it
    None when it did not happen (e.g. static policy, or not lent when the call began)."""
    calls = [(s, s + n) for kind, _c, s, n in flows if kind == "call"]
    if not calls:
        return {"restore_s": None, "lend_after_call_s": None}
    start, stop = calls[0]

    def first(frm, to, after):
        for d in decisions:
            if d["from"] == frm and d["to"] == to and d["time_s"] >= after:
                return round(d["time_s"] - after, 3)
        return None

    restore = first("LENT", "NORMAL", start)
    if restore is not None and restore > stop - start:
        restore = None          # that restore belongs to something after the call
    return {"restore_s": restore, "lend_after_call_s": first("NORMAL", "LENT", stop)}


# ------------------------------------------------------------------ main run
def run_scenario(name, sc, out_dir, tag="", decisions_path=DEFAULT_DECISIONS):
    flows, duration, mode = sc["flows"], sc["duration"], sc["mode"]
    base = out_dir / (f"{name}_{tag}" if tag else name)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path, ping_path, sum_path = (Path(f"{base}.csv"), Path(f"{base}_ping.csv"),
                                     Path(f"{base}_summary.json"))
    dec_path = Path(f"{base}_decisions.csv")

    if mode == "baseline":
        apply_baseline()
        print(f"[run] {name}: {sc['desc']}  (mode={mode}, {duration} s)")
        print("[run] baseline qdisc: tbf 20mbit on v-lan-gw")
    else:
        q = root_qdisc()
        if not q.startswith("qdisc htb"):
            raise ScenarioError(f"managed mode but v-lan-gw has no HTB tree ({q or 'none'}). "
                                "Start the manager first: sudo ip netns exec gw ./venv/bin/python main.py")
        print(f"[run] {name}: {sc['desc']}  (mode={mode}, {duration} s)")
        print("[run] found HTB tree on v-lan-gw, measuring the manager")

    traffic.start_servers()
    readers, procs, rows = [], [], []
    try:
        with open(csv_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()

            t0 = time.monotonic()
            t0_wall = time.time()        # to line up M5's decisions.log timestamps
            prev = {c: rx_bytes(c) for c in traffic.CLIENTS}
            prev_t = 0.0
            for t in range(1, duration + 1):
                # Wait for the next whole second (sleep, do not busy-wait).
                time.sleep(max(0.0, t0 + t - time.monotonic()))
                now = time.monotonic() - t0
                cur = {c: rx_bytes(c) for c in traffic.CLIENTS}
                span = now - prev_t
                mbps = {c: (cur[c] - prev[c]) * 8 / span / 1e6 for c in traffic.CLIENTS}
                prev, prev_t = cur, now

                row = {k: "" for k in CSV_FIELDS}
                row.update(time_s=t, scenario=name, mode=mode,
                           total_mbps=round(sum(mbps.values()), 3),
                           active=" ".join(active_flows(flows, t)))
                for c in traffic.CLIENTS:
                    row[f"{c}_mbps"] = round(mbps[c], 3)

                for rd in readers:
                    intervals, pings = rd.take()
                    if rd.kind == "call" and intervals:
                        iv = intervals[-1]          # newest 1 s report from the call
                        row["call_mbps"] = round(iv["mbps"], 3)
                        if "jitter_ms" in iv:
                            row["call_jitter_ms"] = iv["jitter_ms"]
                            row["call_loss_pct"] = round(iv["loss_pct"], 3)
                    if rd.kind == "ping":
                        row["ping_replies"] = len(pings)
                        if pings:
                            row["ping_rtt_ms"] = round(sum(pings) / len(pings), 3)

                # Events at this second: flows that end now, flows that start now.
                events = [f"{k}-{c} stop" for k, c, s, n in flows if s + n == t]
                for kind, client, start, secs in flows:
                    if start == t:
                        proc = start_flow(kind, client, secs)
                        procs.append(proc)
                        readers.append(FlowReader(kind, client, proc, t0))
                        events.append(f"{kind}-{client} start")
                row["event"] = "; ".join(events)

                writer.writerow(row)
                f.flush()                       # results are on disk every second
                rows.append({k: str(v) for k, v in row.items()})
                print(f"  t={t:3d}s  c1={row['c1_mbps']:7.2f}  c2={row['c2_mbps']:7.2f}  "
                      f"c3={row['c3_mbps']:7.2f} Mbit/s  rtt={row['ping_rtt_ms'] or '-':>8}  "
                      f"loss={row['call_loss_pct'] if row['call_loss_pct'] != '' else '-':>6}  {row['event']}")
    finally:
        # Let flows finish, then make sure nothing is left running.
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.terminate()
        for rd in readers:
            rd.thread.join(timeout=2)
        traffic.stop_servers()
        if mode == "baseline":
            remove_baseline()

    # Raw ping replies: exact RTT statistics later (avg, p95).
    samples = []
    with open(ping_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_s", "seq", "rtt_ms", "phase"])
        for rd in readers:
            if rd.kind != "ping":
                continue
            for when, seq, rtt in rd.pings:
                phase = ping_phase(flows, when)
                w.writerow([round(when, 3), seq, rtt, phase])
                samples.append((rtt, phase))

    summary = summarize(rows, samples)
    for rd in readers:
        if rd.kind == "ping" and rd.ping_summary:
            summary["ping_sent"], summary["ping_received"], summary["ping_loss_pct"] = rd.ping_summary
        for err in rd.errors:
            print(f"[run] warning from {rd.kind}-{rd.client}: {err}")
    summary["warnings"] = [e for rd in readers for e in rd.errors]

    # M5 controller decisions during the run (managed mode only).
    written = [csv_path, ping_path, sum_path]
    if mode == "managed":
        start_mode, decisions = read_decisions(decisions_path, t0_wall, duration)
        if not decisions and not start_mode:
            print(f"[run] note: no M5 decisions found in {decisions_path} "
                  "(is main.py running from the repo root?)")
        with open(dec_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["time_s", "from", "to", "msg"])
            w.writeheader()
            w.writerows(decisions)
        written.append(dec_path)
        summary["ctrl_mode_at_start"] = start_mode or None
        summary["ctrl_mode_changes"] = sum(1 for d in decisions if d["to"])
        summary.update(adaptive_timing(flows, decisions))

    with open(sum_path, "w") as f:
        json.dump(summary, f, indent=2)

    give_back_to_user(*written)
    print(f"[run] wrote {csv_path}\n[run] summary: {json.dumps(summary, indent=2)}")
    return csv_path


def give_back_to_user(*paths):
    """Under sudo, files belong to root; hand them back to the real user."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not uid:
        return
    for p in list(paths) + [paths[0].parent]:
        try:
            os.chown(p, int(uid), int(gid))
        except OSError:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="M1 scenario runner")
    ap.add_argument("scenario", nargs="?", help="one of: " + ", ".join(SCENARIOS))
    ap.add_argument("--mode", choices=["baseline", "managed"], help="override the scenario's mode")
    ap.add_argument("--tag", default="", help="suffix for output files, e.g. static12")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder (default ../results)")
    ap.add_argument("--decisions", type=Path, default=DEFAULT_DECISIONS,
                    help="M5's decisions.log (default: repo root)")
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    args = ap.parse_args(argv)

    if args.list or not args.scenario:
        for n, sc in SCENARIOS.items():
            print(f"  {n:14s} {sc['mode']:9s} {sc['duration']:3d}s  {sc['desc']}")
        return 0
    if args.scenario not in SCENARIOS:
        print(f"error: unknown scenario {args.scenario!r}. Use --list.", file=sys.stderr)
        return 2
    if args.tag and not args.tag.replace("_", "").replace("-", "").isalnum():
        print("error: --tag may only contain letters, digits, - and _", file=sys.stderr)
        return 2

    sc = dict(SCENARIOS[args.scenario])
    if args.mode:
        sc["mode"] = args.mode
    try:
        validate_scenario(args.scenario, sc)
        if os.geteuid() != 0:
            raise ScenarioError("run with sudo (needs network namespaces and tc)")
        if not lab_exists():
            raise ScenarioError("lab not found. Run: sudo ./setup_ns.sh")
        run_scenario(args.scenario, sc, args.out, args.tag, args.decisions)
        return 0
    except (ScenarioError, traffic.TrafficError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[run] interrupted; partial CSV kept", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
