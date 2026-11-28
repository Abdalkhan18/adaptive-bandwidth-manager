#!/usr/bin/env python3
"""
testbed/traffic.py  -  M1 traffic generators.

Three kinds of traffic, all from the server namespace (srv) to a client:
    bulk_download(client, secs)  TCP download on port 5201   (the "big download")
    fake_call(client, secs)      UDP 2 Mbit/s on port 5202   (the "video call")
    ping_probe(client, secs)     ICMP ping every 0.2 s       (latency probe)

Each function starts the tool in the client's namespace and returns the running
subprocess.Popen right away (it does not wait). Its stdout is a text pipe, one
line per report, which run_scenario.py reads live with parse_iperf_line() and
parse_ping_line().

Command line (needs root, lab must exist):
    sudo python3 traffic.py servers start | stop | status
    sudo python3 traffic.py bulk c1 10
    sudo python3 traffic.py call c2 10
    sudo python3 traffic.py ping c2 5
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time

# ------------------------------------------------------------------ constants
SERVER_NS = "srv"
CLIENTS = ("c1", "c2", "c3")
CLIENT_IP = {"c1": "10.0.0.2", "c2": "10.0.0.3", "c3": "10.0.0.4"}

SERVER_IP = "192.168.100.2"
# One server address per client so three bulk downloads can all use port 5201
# at once (one iperf3 server only runs one test at a time).
BULK_SERVER_IP = {"c1": "192.168.100.2", "c2": "192.168.100.3", "c3": "192.168.100.4"}

PORT_BULK = 5201    # TCP bulk download  (policy.yaml rule -> class bulk)
PORT_CALL = 5202    # UDP fake call      (policy.yaml rule -> class realtime)
PORT_SPARE = 5203   # free for manual tests

CALL_RATE = "2M"        # fake call bit rate
PING_INTERVAL = 0.2     # seconds between pings (0.2 is the lowest allowed without root)
MAX_SECS = 3600         # refuse silly durations
PID_DIR = "/run/bwm-testbed"


class TrafficError(Exception):
    """Raised for bad arguments or when a traffic tool cannot be started."""


# ------------------------------------------------------------------ validation
def check_client(client):
    if client not in CLIENTS:
        raise TrafficError(f"unknown client {client!r}, expected one of {', '.join(CLIENTS)}")
    return client


def check_secs(secs):
    """Accept a whole number of seconds between 1 and MAX_SECS (int, 10.0 or "10")."""
    value = secs
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TrafficError(f"duration must be a whole number of seconds, got {secs!r}")
    if not 1 <= value <= MAX_SECS:
        raise TrafficError(f"duration must be between 1 and {MAX_SECS} s, got {value}")
    return value


def require_tool(name):
    if shutil.which(name) is None:
        raise TrafficError(f"'{name}' is not installed (sudo apt install {name})")


# ------------------------------------------------------------------ helpers
def ns_cmd(ns, args):
    """Build the command line that runs `args` inside namespace `ns`.
    stdbuf -oL makes the tool flush every line, so we can read reports live."""
    prefix = ["ip", "netns", "exec", ns]
    if shutil.which("stdbuf"):
        prefix += ["stdbuf", "-oL"]
    return prefix + list(args)


def spawn(cmd):
    """Start a command and return the Popen. stdout+stderr go to one text pipe."""
    try:
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
    except OSError as exc:
        raise TrafficError(f"could not start {' '.join(cmd)}: {exc}")


def _pidfile(ip, port):
    return os.path.join(PID_DIR, f"iperf3-{ip}-{port}.pid")


def server_list():
    """Every (address, port) an iperf3 server should listen on."""
    servers = [(ip, PORT_BULK) for ip in sorted(set(BULK_SERVER_IP.values()))]
    servers += [(SERVER_IP, PORT_CALL), (SERVER_IP, PORT_SPARE)]
    return servers


def _read_pid(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ servers
def start_servers():
    """Start one iperf3 server per (address, port) inside srv, as daemons.
    Any servers left from an earlier run are stopped first."""
    require_tool("iperf3")
    stop_servers()
    os.makedirs(PID_DIR, exist_ok=True)
    for ip, port in server_list():
        cmd = ["ip", "netns", "exec", SERVER_NS, "iperf3", "-s", "-D",
               "-B", ip, "-p", str(port), "-I", _pidfile(ip, port)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise TrafficError(f"iperf3 server {ip}:{port} failed: {result.stderr.strip()}")
    # iperf3 writes its pid file just after it forks; give it a moment, then verify.
    time.sleep(0.5)
    missing = [f"{ip}:{port}" for ip, port in server_list()
               if not (_read_pid(_pidfile(ip, port)) and _alive(_read_pid(_pidfile(ip, port))))]
    if missing:
        raise TrafficError("iperf3 servers not running: " + ", ".join(missing))


def stop_servers():
    """Stop the iperf3 servers started by start_servers(). Quiet if none run."""
    if not os.path.isdir(PID_DIR):
        return
    for name in os.listdir(PID_DIR):
        path = os.path.join(PID_DIR, name)
        pid = _read_pid(path)
        if pid and _alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        try:
            os.remove(path)
        except OSError:
            pass


def server_status():
    """Return {'192.168.100.2:5201': True/False, ...}."""
    return {f"{ip}:{port}": bool(_read_pid(_pidfile(ip, port)) and _alive(_read_pid(_pidfile(ip, port))))
            for ip, port in server_list()}


# ------------------------------------------------------------------ traffic
def bulk_download(client, secs):
    """TCP download server -> client for `secs` seconds (iperf3 -R = server sends).
    Prints one report line per second."""
    check_client(client)
    secs = check_secs(secs)
    require_tool("iperf3")
    return spawn(ns_cmd(client, ["iperf3", "-c", BULK_SERVER_IP[client], "-p", str(PORT_BULK),
                                 "-R", "-t", str(secs), "-i", "1", "--forceflush"]))


def fake_call(client, secs):
    """UDP stream at 2 Mbit/s server -> client, like a video call.
    Because the client receives (-R), its reports include jitter and packet loss."""
    check_client(client)
    secs = check_secs(secs)
    require_tool("iperf3")
    return spawn(ns_cmd(client, ["iperf3", "-c", SERVER_IP, "-p", str(PORT_CALL),
                                 "-u", "-b", CALL_RATE, "-R", "-t", str(secs),
                                 "-i", "1", "--forceflush"]))


def ping_probe(client, secs):
    """Ping the server from `client` every 0.2 s for `secs` seconds."""
    check_client(client)
    secs = check_secs(secs)
    require_tool("ping")
    count = max(1, int(round(secs / PING_INTERVAL)))
    return spawn(ns_cmd(client, ["ping", "-n", "-i", str(PING_INTERVAL), "-c", str(count), SERVER_IP]))


# ------------------------------------------------------------------ parsers
# One iperf3 interval line, e.g.
#   [  5]   3.00-4.00   sec  2.38 MBytes  19.9 Mbits/sec
#   [  5]   3.00-4.00   sec   244 KBytes  2.00 Mbits/sec  0.012 ms  0/173 (0%)
_IPERF_RE = re.compile(
    r"^\[\s*(?:\d+|SUM)\]\s+(?P<start>[\d.]+)-(?P<end>[\d.]+)\s+sec\s+"
    r"[\d.]+\s+\w*Bytes\s+(?P<rate>[\d.]+)\s+(?P<unit>[KMG]?)bits/sec"
    r"(?:\s+(?P<jitter>[\d.]+)\s+ms\s+(?P<lost>-?\d+)/(?P<total>\d+)\s+\((?P<pct>[-\d.eE+]+)%\))?"
)
_UNIT = {"": 1e-6, "K": 1e-3, "M": 1.0, "G": 1e3}
_PING_RE = re.compile(r"icmp_seq=(?P<seq>\d+).*time=(?P<rtt>[\d.]+)\s*ms")
_PING_LOSS_RE = re.compile(r"(?P<tx>\d+) packets transmitted, (?P<rx>\d+) received.*?(?P<pct>[\d.]+)% packet loss")


def parse_iperf_line(line):
    """Parse one per-second iperf3 report line.
    Returns {'start','end','mbps'} plus {'jitter_ms','lost','total','loss_pct'} for
    UDP receiver lines, or None for anything else (headers, final summary lines)."""
    if "sender" in line or "receiver" in line:
        return None                       # end-of-test summary, not a 1 s interval
    m = _IPERF_RE.match(line.strip())
    if not m:
        return None
    out = {"start": float(m["start"]), "end": float(m["end"]),
           "mbps": float(m["rate"]) * _UNIT[m["unit"]]}
    if m["jitter"] is not None:
        total = int(m["total"])
        lost = max(0, int(m["lost"]))     # iperf3 can print negative loss for reordering
        out.update(jitter_ms=float(m["jitter"]), lost=lost, total=total,
                   loss_pct=(100.0 * lost / total) if total else 0.0)
    return out


def parse_ping_line(line):
    """Return (seq, rtt_ms) for a ping reply line, else None."""
    m = _PING_RE.search(line)
    return (int(m["seq"]), float(m["rtt"])) if m else None


def parse_ping_summary(line):
    """Return (transmitted, received, loss_pct) for ping's final summary line, else None."""
    m = _PING_LOSS_RE.search(line)
    return (int(m["tx"]), int(m["rx"]), float(m["pct"])) if m else None


# ------------------------------------------------------------------ CLI
def _stream(proc):
    """Print a traffic process's output as it arrives; return its exit code."""
    for line in proc.stdout:
        print(line, end="")
    return proc.wait()


def main(argv=None):
    ap = argparse.ArgumentParser(description="M1 traffic generators (run with sudo)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("servers", help="start/stop the iperf3 servers in srv")
    s.add_argument("action", choices=["start", "stop", "status"])
    for name in ("bulk", "call", "ping"):
        p = sub.add_parser(name)
        p.add_argument("client", choices=CLIENTS)
        p.add_argument("secs", type=int)
    args = ap.parse_args(argv)

    if os.geteuid() != 0:
        print("error: run with sudo (needs network namespaces)", file=sys.stderr)
        return 1
    try:
        if args.cmd == "servers":
            if args.action == "start":
                start_servers()
            elif args.action == "stop":
                stop_servers()
            for addr, ok in server_status().items():
                print(f"  {addr:22s} {'running' if ok else 'stopped'}")
            return 0
        func = {"bulk": bulk_download, "call": fake_call, "ping": ping_probe}[args.cmd]
        return _stream(func(args.client, args.secs))
    except TrafficError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
