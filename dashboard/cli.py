"""Terminal table CLI fallback displaying live bandwidth state every 2 seconds."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any


def _bar(value: float, ceiling: float, width: int = 24) -> str:
    if ceiling <= 0:
        return "[" + (" " * width) + "]"
    ratio = min(1.0, max(0.0, value / ceiling))
    filled = int(round(ratio * width))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


def render_snapshot(state: dict[str, Any]) -> str:
    """Format a state dictionary (section 4.5 schema) into clean terminal tables."""
    ts = state.get("time")
    clock = datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "--:--:--"
    mode = str(state.get("mode", "NORMAL")).upper()
    total_mbps = float(state.get("total_mbps", 0))
    policy_error = state.get("policy_error")

    lines: list[str] = []
    lines.append("=" * 72)
    lines.append(
        f" ADAPTIVE BANDWIDTH MANAGER  |  MODE: {mode:<6}  |  LINK: {total_mbps:g} Mbps  |  {clock}"
    )
    lines.append("=" * 72)

    if policy_error:
        lines.append(f" [!] POLICY ERROR (retaining old policy): {policy_error}")
        lines.append("-" * 72)

    # Classes Table
    lines.append(" TRAFFIC CLASSES")
    lines.append(f" {'Class':<14} {'Usage':>10} {'Min':>8} {'Ceil':>8}   {'Utilization'}")
    lines.append(" " + "-" * 68)
    classes = state.get("classes") or {}
    if not classes:
        lines.append(" (no class data)")
    else:
        for cname, info in classes.items():
            mbps = float(info.get("mbps", 0.0))
            cmin = float(info.get("min", 0.0))
            ceil = float(info.get("ceil", 0.0))
            bar = _bar(mbps, ceil, width=22)
            lines.append(
                f" {cname:<14} {mbps:>7.2f} Mb {cmin:>6.1f} Mb {ceil:>6.1f} Mb   {bar}"
            )

    lines.append("")

    # Clients Table
    lines.append(" CLIENTS")
    lines.append(f" {'Client IP':<16} {'Usage':>10} {'Limit':>10} {'Util':>7}   {'Bar'}")
    lines.append(" " + "-" * 68)
    clients = state.get("clients") or {}
    if not clients:
        lines.append(" (no client data)")
    else:
        for ip, info in clients.items():
            mbps = float(info.get("mbps", 0.0))
            limit = float(info.get("limit_mbps", 0.0))
            pct = (mbps / limit * 100.0) if limit > 0 else 0.0
            bar = _bar(mbps, limit, width=22)
            lines.append(
                f" {ip:<16} {mbps:>7.2f} Mb {limit:>7.1f} Mb {pct:>6.1f}%   {bar}"
            )

    lines.append("")

    # Recent Events
    lines.append(" RECENT ADAPTIVE EVENTS")
    lines.append(" " + "-" * 68)
    events = (state.get("events") or [])[-5:]
    if not events:
        lines.append(" (no events logged yet)")
    else:
        for ev in reversed(events):
            ev_t = ev.get("t")
            ev_clock = datetime.fromtimestamp(ev_t).strftime("%H:%M:%S") if ev_t else "--:--:--"
            lines.append(f" [{ev_clock}] {ev.get('msg', '')}")

    lines.append("=" * 72)
    return "\n".join(lines)


def fetch_remote_state(url: str, timeout: float = 2.0) -> dict[str, Any]:
    endpoint = url.rstrip("/") + "/api/state"
    req = urllib.request.Request(endpoint, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_cli(
    url: str = "http://172.16.0.2:5000",
    shared_state_obj: Any = None,
    interval: float = 2.0,
    once: bool = False,
) -> None:
    """Continuously print live terminal tables from shared_state or dashboard HTTP API."""
    while True:
        try:
            if shared_state_obj is not None and hasattr(shared_state_obj, "snapshot"):
                state = shared_state_obj.snapshot()
            else:
                state = fetch_remote_state(url)
            output = render_snapshot(state)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            output = (
                f"Unable to reach dashboard API at {url}/api/state ({exc})\n"
                "Retrying in 2s... (Tip: run with --url http://127.0.0.1:5000 if local)"
            )

        if not once and sys.stdout.isatty():
            sys.stdout.write("\033[2J\033[H")
        print(output, flush=True)

        if once:
            break
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Adaptive Bandwidth Manager CLI Monitor")
    parser.add_argument(
        "--url",
        default="http://172.16.0.2:5000",
        help="Dashboard base URL (default: http://172.16.0.2:5000)",
    )
    parser.add_argument("--interval", type=float, default=2.0, help="Refresh interval in seconds")
    parser.add_argument("--once", action="store_true", help="Print once and exit")
    args = parser.parse_args()

    try:
        run_cli(url=args.url, interval=args.interval, once=args.once)
    except KeyboardInterrupt:
        print("\nCLI monitor stopped.")


if __name__ == "__main__":
    main()