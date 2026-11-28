"""Flask web dashboard serving live state (/api/state) and active policy (/api/policy)."""

from __future__ import annotations

import argparse
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template

from policy.loader import PolicyError, load_policy
from policy.watcher import bind_shared_state as watcher_bind_state
from policy.watcher import get_last_policy_error, start_watcher

logger = logging.getLogger(__name__)

# Attempt to auto-connect to M5's shared_state module if present on PYTHONPATH
try:
    import shared_state as _m5_shared_state  # type: ignore
except ImportError:
    _m5_shared_state = None


class _FallbackDemoState:
    """Realistic state provider when running dashboard standalone before M5 integration."""

    def __init__(self, policy_path: Path) -> None:
        self._lock = threading.Lock()
        self._policy_path = policy_path
        self._policy: dict[str, Any] = load_policy(policy_path)
        self._start_time = time.time()
        self._events: list[dict[str, Any]] = [
            {"t": int(self._start_time), "msg": "Standalone preview mode started (no M5 loop attached)"}
        ]
        self._last_mode = "NORMAL"

    def set_policy(self, new_policy: dict[str, Any]) -> None:
        with self._lock:
            self._policy = new_policy
            self._events.append(
                {"t": int(time.time()), "msg": "Policy hot-reloaded from policy.yaml"}
            )
            self._events = self._events[-30:]

    def get_policy(self) -> dict[str, Any]:
        with self._lock:
            return self._policy

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = int(time.time())
            elapsed = now - int(self._start_time)
            # Cycle every 16 seconds between NORMAL (call active) and LENT (call idle)
            phase = elapsed % 16
            mode = "LENT" if phase >= 8 else "NORMAL"

            if mode != self._last_mode:
                if mode == "LENT":
                    msg = "realtime idle 3 cycles: bulk ceil 12 -> 20"
                else:
                    msg = "realtime active: bulk ceil 20 -> 12"
                self._events.append({"t": now, "msg": msg})
                self._events = self._events[-30:]
                self._last_mode = mode

            policy = self._policy
            total_mbps = policy["total_mbps"]
            classes_out: dict[str, dict[str, Any]] = {}

            for cname, ccfg in policy["classes"].items():
                if cname == "realtime":
                    mbps = 2.05 if mode == "NORMAL" else 0.02
                    ceil_val = ccfg["max_mbps"]
                elif cname == "bulk":
                    ceil_val = ccfg["max_mbps"] if mode == "LENT" else ccfg["normal_max_mbps"]
                    mbps = round(min(ceil_val * 0.96, ceil_val - 0.2 + 0.15 * math.sin(elapsed)), 2)
                else:
                    ceil_val = ccfg["normal_max_mbps"]
                    mbps = round(ccfg["min_mbps"] * 0.5, 2)

                classes_out[cname] = {
                    "mbps": max(0.0, round(mbps, 2)),
                    "min": ccfg["min_mbps"],
                    "ceil": ceil_val,
                }

            clients_out: dict[str, dict[str, Any]] = {}
            bulk_total = classes_out.get("bulk", {}).get("mbps", 0.0)
            rt_total = classes_out.get("realtime", {}).get("mbps", 0.0)

            for idx, client in enumerate(policy["clients"]):
                ip = client["ip"]
                limit = client["limit_mbps"]
                if idx == 0:
                    c_mbps = min(limit, bulk_total)
                elif idx == 1:
                    c_mbps = min(limit, rt_total)
                else:
                    c_mbps = 0.0
                clients_out[ip] = {
                    "mbps": round(c_mbps, 2),
                    "limit_mbps": limit,
                }

            return {
                "time": now,
                "mode": mode,
                "total_mbps": total_mbps,
                "clients": clients_out,
                "classes": classes_out,
                "events": list(self._events),
                "policy_error": get_last_policy_error(),
            }


_external_shared_state: Any = _m5_shared_state
_active_policy_cache: dict[str, Any] | None = None
_policy_path_ref: Path = Path(os.environ.get("BWMANAGER_POLICY", "policy.yaml"))
_fallback_state: _FallbackDemoState | None = None


def bind_shared_state(shared_state_obj: Any, policy_path: str | Path | None = None) -> None:
    """Attach M5's shared_state instance to the Flask app and policy watcher."""
    global _external_shared_state, _policy_path_ref
    _external_shared_state = shared_state_obj
    if policy_path is not None:
        _policy_path_ref = Path(policy_path)
    watcher_bind_state(shared_state_obj)


def set_active_policy(policy: dict[str, Any]) -> None:
    """Update cached active policy served by /api/policy."""
    global _active_policy_cache
    _active_policy_cache = policy
    if _fallback_state is not None:
        _fallback_state.set_policy(policy)


def _get_fallback_state() -> _FallbackDemoState:
    global _fallback_state
    if _fallback_state is None:
        _fallback_state = _FallbackDemoState(_policy_path_ref)
    return _fallback_state


def create_app(
    shared_state_obj: Any = None,
    policy_path: str | Path | None = None,
) -> Flask:
    """Create and configure the Flask dashboard application."""
    if shared_state_obj is not None:
        bind_shared_state(shared_state_obj, policy_path=policy_path)
    elif policy_path is not None:
        global _policy_path_ref
        _policy_path_ref = Path(policy_path)

    flask_app = Flask(__name__, template_folder="templates")
    flask_app.config["JSON_SORT_KEYS"] = False

    # Suppress noisy per-poll werkzeug access logs while preserving errors
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    @flask_app.route("/")
    def index() -> str:
        return render_template("index.html")

    @flask_app.route("/api/state")
    def api_state():
        state_provider = _external_shared_state
        if state_provider is not None and hasattr(state_provider, "snapshot"):
            snap = dict(state_provider.snapshot())
        else:
            snap = _get_fallback_state().snapshot()

        # Always reflect watcher's latest policy_error if M5 hasn't overwritten it
        watcher_err = get_last_policy_error()
        if watcher_err is not None:
            snap["policy_error"] = watcher_err
        else:
            snap.setdefault("policy_error", None)

        return jsonify(snap)

    @flask_app.route("/api/policy")
    def api_policy():
        if _active_policy_cache is not None:
            return jsonify({"policy": _active_policy_cache, "error": get_last_policy_error()})
        try:
            pol = load_policy(_policy_path_ref)
            return jsonify({"policy": pol, "error": get_last_policy_error()})
        except PolicyError as exc:
            if _fallback_state is not None:
                return jsonify({"policy": _fallback_state.get_policy(), "error": str(exc)})
            return jsonify({"policy": None, "error": str(exc)}), 400

    return flask_app


app = create_app()


def start_dashboard(
    shared_state_obj: Any = None,
    policy_path: str | Path | None = None,
    host: str = "0.0.0.0",
    port: int = 5000,
) -> threading.Thread:
    """Start the Flask dashboard in a daemon thread (safe for M5 integration)."""
    if shared_state_obj is not None or policy_path is not None:
        bind_shared_state(shared_state_obj, policy_path=policy_path)

    thread = threading.Thread(
        target=app.run,
        kwargs={"host": host, "port": port, "use_reloader": False, "threaded": True},
        name="flask-dashboard",
        daemon=True,
    )
    thread.start()
    return thread


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Adaptive Bandwidth Manager web dashboard")
    parser.add_argument("--policy", default="policy.yaml", help="Path to policy.yaml")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=5000, help="Bind port (default: 5000)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    policy_file = Path(args.policy)
    bind_shared_state(_external_shared_state, policy_path=policy_file)

    # Start policy watcher so live YAML edits and error banners work in standalone mode
    start_watcher(policy_file, on_change=set_active_policy)

    logger.info("Starting dashboard on http://%s:%d (policy: %s)", args.host, args.port, policy_file)
    app.run(host=args.host, port=args.port, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()