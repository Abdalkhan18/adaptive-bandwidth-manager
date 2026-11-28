#!/usr/bin/env python3
"""
presenter/app.py - the live demo console for the class presentation.

One web page that drives the whole demo (Team Guide section 8) with buttons and
shows the measurements live. It does not add any networking logic of its own:
every button calls the teammates' tools.

    Build / tear down the lab      -> M1 testbed/setup_ns.sh, teardown.sh
    Baseline on / off              -> M1's dumb 20 Mbit link (tbf), on v-lan-gw
    Start / stop the manager       -> M5 main.py inside gw (M2 + M3 + M4 + M5)
    Downloads, call, ping          -> M1 testbed/traffic.py (iperf3, ping)
    Live throughput per client     -> client interface byte counters (like M1's runner)
    Call jitter / loss, ping RTT   -> parsed with M1's parsers
    Mode NORMAL/LENT, ceilings     -> M2's dashboard API (/api/state), fed by M5
    tc tree / nft rules / log      -> M3 enforcer stats, M4's table, M5's decisions.log
    Policy editor                  -> writes policy.yaml; M2's watcher hot-reloads it
    Scenarios + graphs             -> M1 run_scenario.py and graphs.py

Run on the lab machine, from the repo root:
    sudo ./venv/bin/python presenter/app.py          # then open http://localhost:8080
Without root (or on any laptop), open presenter/static/index.html?sim=1 for the
built-in simulation (clearly labelled as such).
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

REPO = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "testbed"))

import traffic                                   # noqa: E402  (M1)
from policy.loader import PolicyError, load_policy   # noqa: E402  (M2)

POLICY_FILE = REPO / "policy.yaml"
DECISIONS = REPO / "decisions.log"
RESULTS = REPO / "results"
LAN_IF = "v-lan-gw"
CLIENTS = ["c1", "c2", "c3"]
DASHBOARD_URL = "http://172.16.0.2:5000"
NAMESPACES = {"gw", "sw", "srv", "c1", "c2", "c3"}

app = Flask(__name__, static_folder=None)
lock = threading.RLock()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def sh(cmd, timeout=20, cwd=REPO):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return r.returncode, (r.stdout + r.stderr).strip()
    except FileNotFoundError as e:
        return 127, str(e)
    except subprocess.TimeoutExpired:
        return 124, f"timed out: {' '.join(cmd)}"


def gw(*args, timeout=10):
    return sh(["ip", "netns", "exec", "gw", *args], timeout=timeout)


def lab_exists():
    rc, out = sh(["ip", "netns", "list"])
    names = {line.split()[0] for line in out.splitlines() if line.strip()}
    return NAMESPACES <= names


def root_qdisc():
    rc, out = gw("tc", "qdisc", "show", "dev", LAN_IF, "root")
    return out.splitlines()[0] if rc == 0 and out else ""


def rx_bytes(client):
    rc, out = sh(["ip", "netns", "exec", client, "cat",
                  f"/sys/class/net/v-{client}/statistics/rx_bytes"], timeout=3)
    try:
        return int(out)
    except ValueError:
        return None


def fail(msg, code=400):
    return jsonify({"ok": False, "msg": msg}), code


# --------------------------------------------------------------------------
# state: manager process, traffic flows, live sampler
# --------------------------------------------------------------------------

class State:
    def __init__(self):
        self.manager = None            # Popen of main.py
        self.manager_log = REPO / "results" / "presenter_manager.out"
        self.baseline = False
        self.flows = {}                # (kind, client) -> dict(proc, end, ...)
        self.call = None               # latest call report
        self.pings = deque()           # (time, rtt)
        self.ping_lost = deque()       # (time, lost?) for loss display
        self.prev_rx = {}
        self.prev_t = None
        self.sample = {}
        self.dash = {}
        self.notices = deque(maxlen=20)
        self.scenario = {"running": False, "name": None, "lines": deque(maxlen=200), "rc": None}


S = State()


def manager_running():
    return S.manager is not None and S.manager.poll() is None


def link_state():
    q = root_qdisc()
    if not q:
        return "none" if not lab_exists() else "unshaped"
    if S.baseline:
        return "baseline"
    if q.startswith("qdisc htb") and manager_running():
        return "managed"
    if q.startswith("qdisc tbf"):
        return "baseline"
    return "managed" if q.startswith("qdisc htb") else "other"


def _reader(key, proc, kind):
    tail = deque(maxlen=6)
    for line in proc.stdout:
        if line.strip():
            tail.append(line.strip())
        if kind == "call":
            r = traffic.parse_iperf_line(line)
            if r and "jitter_ms" in r:
                S.call = dict(r, at=time.time())
        elif kind == "ping":
            p = traffic.parse_ping_line(line)
            if p:
                S.pings.append((time.time(), p[1]))
    rc = proc.wait()
    # A flow that dies on its own (not stopped by us) is reported on the page.
    if rc not in (0, -15) and not getattr(proc, "stopped_by_us", False):
        detail = " | ".join(t for t in tail if "error" in t.lower()) or (tail[-1] if tail else "")
        S.notices.append({"t": time.time(), "msg": f"{kind} on {key[1]} ended with an error: {detail}"})


def start_flow(kind, client, secs):
    if not lab_exists():
        raise RuntimeError("build the lab first")
    key = (kind, client)
    old = S.flows.get(key)
    if old and old["proc"].poll() is None:
        raise RuntimeError(f"{kind} on {client} is already running")
    # M1's start_servers() restarts every server (right for one scenario run),
    # so only call it when they are not all up: a restart would kill running tests.
    if kind in ("bulk", "call") and not all(traffic.server_status().values()):
        traffic.start_servers()
    fn = {"bulk": traffic.bulk_download, "call": traffic.fake_call, "ping": traffic.ping_probe}[kind]
    proc = fn(client, secs)
    S.flows[key] = {"proc": proc, "end": time.time() + secs, "kind": kind, "client": client}
    threading.Thread(target=_reader, args=(key, proc, kind), daemon=True).start()


def stop_flow(kind, client):
    f = S.flows.pop((kind, client), None)
    if f and f["proc"].poll() is None:
        f["proc"].stopped_by_us = True
        f["proc"].terminate()
        try:
            f["proc"].wait(3)
        except subprocess.TimeoutExpired:
            f["proc"].kill()
    if kind == "call":
        S.call = None


def stop_all_flows():
    for kind, client in list(S.flows):
        stop_flow(kind, client)


def sampler():
    """Once per second: per-client Mbps, call quality, ping RTT, controller state."""
    while True:
        t0 = time.time()
        try:
            sample_once()
        except Exception as err:            # never let the sampler die
            S.sample = {"t": time.time(), "error": str(err)}
        time.sleep(max(0.0, 1.0 - (time.time() - t0)))


def sample_once():
    now = time.time()
    sample = {"t": now}
    if lab_exists():
        rx = {c: rx_bytes(c) for c in CLIENTS}
        if S.prev_t is not None:
            dt = now - S.prev_t
            for c in CLIENTS:
                if rx[c] is not None and S.prev_rx.get(c) is not None and dt > 0:
                    sample[c] = max(0.0, (rx[c] - S.prev_rx[c]) * 8 / dt / 1e6)
        S.prev_rx, S.prev_t = rx, now
    else:
        S.prev_rx, S.prev_t = {}, None

    # call quality: only while a call runs and its report is fresh
    call_on = any(k == ("call", c) and f["proc"].poll() is None
                  for k, f in S.flows.items() for c in CLIENTS)
    if call_on and S.call and now - S.call["at"] < 2.5:
        sample.update(call_mbps=S.call["mbps"], jitter_ms=S.call["jitter_ms"],
                      loss_pct=S.call["loss_pct"])

    while S.pings and now - S.pings[0][0] > 1.5:
        S.pings.popleft()
    if S.pings:
        sample["rtt_ms"] = sum(r for _, r in S.pings) / len(S.pings)

    # controller view from M2's dashboard (fed by M5's shared_state)
    S.dash = {}
    if manager_running():
        try:
            with urllib.request.urlopen(DASHBOARD_URL + "/api/state", timeout=0.6) as resp:
                S.dash = json.loads(resp.read().decode())
        except Exception:
            S.dash = {}
    bulk = (S.dash.get("classes") or {}).get("bulk") or {}
    rt = (S.dash.get("classes") or {}).get("realtime") or {}
    if bulk:
        sample.update(bulk_ceil=bulk.get("ceil"), bulk_mbps=bulk.get("mbps"),
                      realtime_mbps=rt.get("mbps"))
    S.sample = sample

    # forget finished flows
    for key, f in list(S.flows.items()):
        if f["proc"].poll() is not None:
            S.flows.pop(key, None)


# --------------------------------------------------------------------------
# routes: page
# --------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(STATIC, path)


@app.route("/results/<path:name>")
def result_file(name):
    return send_from_directory(RESULTS, name)


# --------------------------------------------------------------------------
# routes: live data
# --------------------------------------------------------------------------

def read_events(n=40):
    if not DECISIONS.exists():
        return []
    lines = DECISIONS.read_text(errors="replace").splitlines()[-n:]
    return [ln for ln in lines if ln.strip()]


@app.route("/api/live")
def api_live():
    now = time.time()
    flows = [{"kind": f["kind"], "client": f["client"], "left": max(0, int(f["end"] - now))}
             for f in S.flows.values() if f["proc"].poll() is None]
    return jsonify({
        "sim": False,
        "root": os.geteuid() == 0,
        "lab": lab_exists(),
        "manager": manager_running(),
        "link": link_state(),
        "mode": S.dash.get("mode") if manager_running() else None,
        "idle_count": S.dash.get("idle_count"),
        "policy_error": S.dash.get("policy_error"),
        "sample": S.sample,
        "flows": flows,
        "events": read_events(),
        "scenario": {"running": S.scenario["running"], "name": S.scenario["name"],
                     "rc": S.scenario["rc"], "tail": list(S.scenario["lines"])[-12:]},
        "dashboard_url": DASHBOARD_URL,
        "notices": list(S.notices),
    })


@app.route("/api/panel/<name>")
def api_panel(name):
    if name == "tc":
        if not lab_exists():
            return jsonify({"text": "Lab not built."})
        rc, stats = gw(sys.executable, "-m", "enforcer.tc", "stats")
        rc2, raw = gw("tc", "-s", "class", "show", "dev", LAN_IF)
        rc3, qd = gw("tc", "qdisc", "show", "dev", LAN_IF)
        head = "$ python3 -m enforcer.tc stats     (M3)\n" + (stats if rc == 0 else
                                                                "(no M3 tree: manager not running)")
        return jsonify({"text": f"{head}\n\n$ tc qdisc show dev {LAN_IF}\n{qd}\n\n"
                                f"$ tc -s class show dev {LAN_IF}\n{raw or '(no classes)'}"})
    if name == "nft":
        if not lab_exists():
            return jsonify({"text": "Lab not built."})
        rc, out = gw("nft", "list", "table", "ip", "shaper")
        text = "$ nft list table ip shaper     (M4: marks + counters)\n" + (
            out if rc == 0 else "(no 'shaper' table: manager not running)")
        rc2, out2 = gw("nft", "list", "table", "ip", "m3_classify")
        if rc2 == 0:
            text += ("\n\n$ nft list table ip m3_classify     (M3 fallback: mark -> HTB leaf, "
                     "used only when the kernel lacks the tc 'fw' filter)\n" + out2)
        return jsonify({"text": text})
    if name == "log":
        return jsonify({"text": "\n".join(read_events(200)) or "(decisions.log is empty)"})
    if name == "policy":
        return jsonify({"text": POLICY_FILE.read_text()})
    if name == "manager":
        p = S.manager_log
        return jsonify({"text": p.read_text(errors="replace")[-6000:] if p.exists() else ""})
    return fail("unknown panel", 404)


@app.route("/api/policy", methods=["POST"])
def api_policy():
    text = (request.get_json(silent=True) or {}).get("text", "")
    # Validate with M2's loader first, so the presenter can say what will happen.
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
        tmp.write(text)
        tmp_path = tmp.name
    try:
        load_policy(tmp_path)
        error = None
    except PolicyError as err:
        error = str(err)
    finally:
        os.unlink(tmp_path)
    # Save either way (atomically): an invalid file is scenario S7 - M2's watcher
    # keeps the old policy and shows the error banner.
    fd, tmp2 = tempfile.mkstemp(dir=REPO, suffix=".yaml.tmp")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp2, POLICY_FILE)
    return jsonify({"ok": error is None, "error": error,
                    "msg": "saved: valid, the manager reloads it in about 1 s" if error is None
                    else "saved an INVALID policy: the old one keeps running (S7)"})


@app.route("/api/results")
def api_results():
    out = []
    if RESULTS.exists():
        for summ in sorted(RESULTS.glob("*_summary.json")):
            name = summ.name[:-len("_summary.json")]
            try:
                data = json.loads(summ.read_text())
            except ValueError:
                data = {}
            out.append({"name": name, "summary": data})
        images = sorted(p.name for p in RESULTS.glob("*.png"))
    else:
        images = []
    return jsonify({"runs": out, "images": images, "base": "results/"})


# --------------------------------------------------------------------------
# routes: actions
# --------------------------------------------------------------------------

def need_root():
    if os.geteuid() != 0:
        raise RuntimeError("the presenter must run as root: sudo ./venv/bin/python presenter/app.py")


def do_lab_setup():
    need_root()
    if lab_exists():
        return "lab already built"
    rc, out = sh(["bash", str(REPO / "testbed" / "setup_ns.sh")], timeout=120)
    if rc != 0:
        raise RuntimeError("setup_ns.sh failed:\n" + out[-1500:])
    return "lab built: gw, sw, srv, c1, c2, c3"


def do_lab_teardown():
    need_root()
    stop_all_flows()
    do_manager_stop(quiet=True)
    S.baseline = False
    rc, out = sh(["bash", str(REPO / "testbed" / "teardown.sh"), "--quiet"], timeout=60)
    return "lab removed" if rc == 0 else "teardown finished with warnings:\n" + out[-800:]


BASELINE_TBF = ["tbf", "rate", "20mbit", "burst", "32kb", "latency", "400ms"]   # M1's baseline


def do_baseline_on():
    need_root()
    if not lab_exists():
        raise RuntimeError("build the lab first")
    if manager_running():
        raise RuntimeError("stop the manager first (the baseline replaces its tc tree)")
    rc, out = gw("tc", "qdisc", "replace", "dev", LAN_IF, "root", *BASELINE_TBF)
    if rc != 0 and "kind is unknown" in out:
        # Kernel without sch_tbf: the same 'dumb' link as one HTB class + one big FIFO.
        gw("tc", "qdisc", "del", "dev", LAN_IF, "root")
        for args in (["qdisc", "add", "dev", LAN_IF, "root", "handle", "1:", "htb", "default", "1"],
                     ["class", "add", "dev", LAN_IF, "parent", "1:", "classid", "1:1", "htb",
                      "rate", "20mbit", "ceil", "20mbit"],
                     ["qdisc", "add", "dev", LAN_IF, "parent", "1:1", "handle", "10:", "pfifo",
                      "limit", "700"]):
            rc, out = gw("tc", *args)
            if rc != 0:
                raise RuntimeError("baseline failed: " + out)
        S.baseline = True
        return "baseline on: dumb 20 Mbit link, one queue, no priorities (HTB form: no tbf in this kernel)"
    if rc != 0:
        raise RuntimeError("baseline failed: " + out)
    S.baseline = True
    return "baseline on: dumb 20 Mbit link (tbf), no priorities"


def do_baseline_off():
    need_root()
    if S.baseline or root_qdisc().startswith("qdisc tbf"):
        gw("tc", "qdisc", "del", "dev", LAN_IF, "root")
    S.baseline = False
    return "baseline off: link unshaped"


def do_manager_start():
    need_root()
    if not lab_exists():
        raise RuntimeError("build the lab first")
    if manager_running():
        return "manager already running"
    if S.baseline:
        do_baseline_off()
    S.manager_log.parent.mkdir(exist_ok=True)
    log = open(S.manager_log, "w")
    S.manager = subprocess.Popen(["ip", "netns", "exec", "gw", sys.executable, "main.py"],
                                 cwd=REPO, stdout=log, stderr=subprocess.STDOUT,
                                 preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    for _ in range(40):
        time.sleep(0.25)
        if S.manager.poll() is not None:
            raise RuntimeError("main.py exited:\n" + S.manager_log.read_text()[-1500:])
        if root_qdisc().startswith("qdisc htb"):
            return "manager started: tc tree + nft rules in place, controller running"
    return "manager starting..."


def do_manager_stop(quiet=False):
    if not manager_running():
        S.manager = None
        return "manager not running"
    S.manager.send_signal(signal.SIGTERM)          # main.py treats SIGTERM like Ctrl+C
    try:
        S.manager.wait(15)
    except subprocess.TimeoutExpired:
        S.manager.kill()
    S.manager = None
    return "manager stopped: tc tree and nft rules removed"


def do_scenario(name):
    need_root()
    if S.scenario["running"]:
        raise RuntimeError("a scenario is already running")
    S.scenario.update(running=True, name=name, rc=None)
    S.scenario["lines"].clear()

    def run():
        try:
            proc = subprocess.Popen([sys.executable, "-u", "testbed/run_scenario.py", name],
                                    cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True)
            for line in proc.stdout:
                S.scenario["lines"].append(line.rstrip())
            rc = proc.wait()
            if rc == 0:
                csvs = [str(RESULTS / f"{n}.csv") for n in ("baseline", name)
                        if (RESULTS / f"{n}.csv").exists()]
                if name != "baseline" and len(csvs) == 2:
                    sh([sys.executable, "testbed/graphs.py", *csvs], timeout=120)
                else:
                    sh([sys.executable, "testbed/graphs.py", str(RESULTS / f"{name}.csv")], timeout=120)
                S.scenario["lines"].append("[presenter] graphs updated (Results tab)")
            S.scenario["rc"] = rc
        finally:
            S.scenario["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return f"scenario '{name}' started (see the output under Results)"


@app.route("/api/action", methods=["POST"])
def api_action():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    try:
        with lock:
            if action == "lab_setup":
                msg = do_lab_setup()
            elif action == "lab_teardown":
                msg = do_lab_teardown()
            elif action == "baseline_on":
                msg = do_baseline_on()
            elif action == "baseline_off":
                msg = do_baseline_off()
            elif action == "manager_start":
                msg = do_manager_start()
            elif action == "manager_stop":
                msg = do_manager_stop()
            elif action == "traffic_start":
                need_root()
                kind, client = body.get("kind"), body.get("client")
                secs = int(body.get("secs", 60))
                start_flow(kind, client, secs)
                msg = f"{kind} on {client} started for {secs} s"
            elif action == "traffic_stop":
                stop_flow(body.get("kind"), body.get("client"))
                msg = f"{body.get('kind')} on {body.get('client')} stopped"
            elif action == "traffic_stop_all":
                stop_all_flows()
                msg = "all traffic stopped"
            elif action == "scenario":
                msg = do_scenario(body.get("name", "adaptive"))
            else:
                return fail(f"unknown action {action!r}")
        return jsonify({"ok": True, "msg": msg})
    except (RuntimeError, traffic.TrafficError) as err:
        return fail(str(err))


def shutdown(*_):
    stop_all_flows()
    do_manager_stop(quiet=True)
    if S.baseline:
        do_baseline_off()
    os._exit(0)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Adaptive Bandwidth Manager - presenter console")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("warning: not root - the page loads, but buttons need: sudo ./venv/bin/python "
              "presenter/app.py   (or open presenter/static/index.html?sim=1 for the simulation)")
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    threading.Thread(target=sampler, daemon=True, name="sampler").start()
    print(f"Presenter console: http://localhost:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
