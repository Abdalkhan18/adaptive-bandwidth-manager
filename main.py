#!/usr/bin/env python3
"""
main.py  (M5) - starts the whole Adaptive Bandwidth Manager.

Order of start-up (Team Guide, M5 step 1):
    1. load policy.yaml                         (M2 load_policy)
    2. build the tc tree                        (M3 apply_policy)
    3. install the nft marking/counting rules   (M4 apply_rules)
    4. start the policy watcher thread          (M2 watch_policy)
    5. start the dashboard thread               (M2 Flask app)
    6. run the adaptive control loop            (M5, this file + controller/adaptive.py)
    Ctrl+C -> M4 cleanup() and M3 cleanup(), so the gateway is left clean.

Real lab run (inside the gateway namespace, as root):
    sudo ip netns exec gw ./venv/bin/python main.py

Without root and without the other modules (simulated traffic):
    python3 main.py --mock --no-dashboard
"""

import argparse
import importlib
import signal
import sys
import threading
import time
from types import SimpleNamespace

import shared_state
from controller.adaptive import AdaptiveController
from controller.decision_log import DecisionLog


# --------------------------------------------------------------------------
# Finding the other modules
# --------------------------------------------------------------------------

def _import_first(names):
    """Import every module in `names` that exists; return the list of modules."""
    found = []
    for name in names:
        try:
            found.append(importlib.import_module(name))
        except ImportError as err:
            # Silently skip a module that simply isn't there. But if it IS there and
            # fails because of its own bad import, say so - otherwise it is very
            # confusing later ("apply_rules not found" although nft.py exists).
            if err.name and name.startswith(err.name):
                continue
            print(f"[main] {name} exists but could not be imported: {err}")
    return found


def _check(result, what):
    """
    M4's functions (and maybe M3's) return False instead of raising when tc/nft
    fails. Turn that into an exception, so main.py never carries on as if a
    failed step had worked. None or True count as success.
    """
    if result is False:
        raise RuntimeError(f"{what} reported failure (see its message above)")
    return result


def _pick(func_name, modules, owner):
    """Return the first function called func_name found in modules."""
    for module in modules:
        if hasattr(module, func_name):
            return getattr(module, func_name)
    looked = ", ".join(m.__name__ for m in modules) or "nothing (no module found)"
    raise ImportError(f"{owner}: function {func_name}() not found; looked in {looked}")


def load_backends(use_mock):
    """
    Collect the M2/M3/M4 functions M5 needs into one object.
    Only this function knows the module names, so if a teammate names a file
    differently, this is the only place to change.
    """
    if use_mock:
        from mocks import mock_nft, mock_policy, mock_tc
        m2 = [mock_policy]
        m3 = [mock_tc]
        m4 = [mock_nft]
        dashboard = _import_first(["dashboard.app"])   # use the real dashboard if present
    else:
        m2 = _import_first(["policy.loader", "policy.watcher"])
        m3 = _import_first(["enforcer.tc"])
        m4 = _import_first(["classify.nft", "monitor.usage", "classify.monitor.usage"])
        dashboard = _import_first(["dashboard.app"])

    m3_cleanup = _pick("cleanup", m3, "M3")
    m4_cleanup = _pick("cleanup", m4, "M4")
    return SimpleNamespace(
        load_policy=_pick("load_policy", m2, "M2"),
        watch_policy=_pick("watch_policy", m2, "M2"),
        apply_policy=_pick("apply_policy", m3, "M3"),
        update_class=_pick("update_class", m3, "M3"),
        tc_cleanup=m3_cleanup,
        apply_rules=_pick("apply_rules", m4, "M4"),
        get_usage=_pick("get_usage", m4, "M4"),
        get_class_usage=_pick("get_class_usage", m4, "M4"),
        nft_cleanup=m4_cleanup,
        dashboard_app=getattr(dashboard[0], "app", None) if dashboard else None,
    )


# --------------------------------------------------------------------------
# The manager: glue between all modules
# --------------------------------------------------------------------------

class Manager:
    def __init__(self, policy_path, backends, log_path="decisions.log",
                 poll_override=None, echo=True):
        self.policy_path = policy_path
        self.b = backends
        self.poll_override = poll_override
        self.decisions = DecisionLog(log_path, echo=echo)
        # One lock so a policy reload never happens in the middle of a control cycle.
        self.lock = threading.Lock()
        self.policy = None
        self.controller = None
        self.cycle_errors = 0

    # ---- start-up -------------------------------------------------------

    def start(self):
        """Steps 1 to 3: load the policy and apply it to tc and nft."""
        self.policy = self.b.load_policy(self.policy_path)     # raises if the YAML is bad
        self.apply_both(self.policy)                            # M3 tc tree + M4 nft rules
        self.controller = AdaptiveController(self.policy, self.b.update_class,
                                             log=self.decisions.record)
        shared_state.update(policy_error=None, total_mbps=self.policy.get("total_mbps", 0),
                            policy=self.policy)
        self.publish({}, {})

    def start_watcher(self):
        """Step 4: M2 watches policy.yaml and calls on_policy_change for valid edits."""
        def run():
            try:
                self.b.watch_policy(self.policy_path, self.on_policy_change)
            except Exception as err:
                self.decisions.record(f"policy watcher stopped: {err}", level="ERROR")
        threading.Thread(target=run, name="policy-watcher", daemon=True).start()

    def start_dashboard(self, host="0.0.0.0", port=5000):
        """Step 5: run M2's Flask app in a background thread."""
        app = self.b.dashboard_app
        if app is None:
            self.decisions.record("dashboard not found (dashboard/app.py with 'app'); "
                                  "running without it", level="WARN")
            return

        def run():
            try:
                # use_reloader=False is required when Flask runs in a thread
                app.run(host=host, port=port, debug=False, use_reloader=False)
            except Exception as err:
                self.decisions.record(f"dashboard stopped: {err}", level="ERROR")
        threading.Thread(target=run, name="dashboard", daemon=True).start()

    # ---- policy hot reload ---------------------------------------------

    def apply_both(self, policy):
        """M3 builds the HTB tree, then M4 installs marks and counters."""
        _check(self.b.apply_policy(policy), "M3 apply_policy")
        _check(self.b.apply_rules(policy), "M4 apply_rules")

    def on_policy_change(self, new_policy):
        """Called by M2's watcher (in its own thread) with a new, valid policy."""
        with self.lock:
            try:
                self.apply_both(new_policy)
            except Exception as err:
                self.decisions.record(f"new policy could not be applied: {err}; "
                                      "re-applying the previous policy", level="ERROR")
                shared_state.update(policy_error=f"policy could not be applied: {err}")
                try:
                    self.apply_both(self.policy)
                except Exception as err2:
                    self.decisions.record(f"previous policy also failed: {err2}", level="ERROR")
                # tc was rebuilt (bulk back at normal_max), so the controller must be NORMAL
                self.controller.reset(self.policy, reason="policy rollback")
                return
            self.policy = new_policy
            # apply_policy rebuilt the tree with bulk at normal_max -> controller back to NORMAL
            self.controller.reset(new_policy, reason="policy reloaded")
            shared_state.update(policy_error=None, total_mbps=new_policy.get("total_mbps", 0),
                                policy=new_policy)

    # ---- control loop ---------------------------------------------------

    def control_cycle(self):
        """One cycle: measure, decide, publish."""
        with self.lock:
            class_usage = self.b.get_class_usage()      # M4: {'realtime': 0.3, 'bulk': 11.8, ...}
            self.controller.step(class_usage)           # may call M3 update_class()
            client_usage = self.b.get_usage()           # M4: {'10.0.0.2': 4.2, ...}
            self.publish(class_usage, client_usage)

    def publish(self, class_usage, client_usage):
        """Write the dashboard view (Team Guide 4.5) into shared_state."""
        classes = {}
        for name, cfg in self.policy.get("classes", {}).items():
            if name == self.controller.bulk_class and self.controller.enabled:
                ceil = self.controller.bulk_ceiling()
            else:
                ceil = cfg.get("normal_max_mbps", cfg["max_mbps"])
            classes[name] = {"mbps": _mbps(class_usage, name),
                             "min": cfg["min_mbps"], "ceil": ceil}

        clients = {}
        for client in self.policy.get("clients", []):
            ip = client["ip"]
            clients[ip] = {"mbps": _mbps(client_usage, ip), "limit_mbps": client["limit_mbps"]}

        shared_state.update(time=int(time.time()), mode=self.controller.mode,
                            idle_count=self.controller.idle_count,
                            classes=classes, clients=clients)

    def poll_seconds(self):
        if self.poll_override is not None:
            return self.poll_override
        return self.policy.get("poll_seconds", 2)

    def run_loop(self, max_cycles=None):
        """Step 6: run cycles until Ctrl+C (or until max_cycles, used by tests)."""
        done = 0
        while max_cycles is None or done < max_cycles:
            started = time.time()
            try:
                self.control_cycle()
            except Exception as err:
                # One bad cycle must never stop the controller.
                self.cycle_errors += 1
                self.decisions.record(f"control cycle failed: {type(err).__name__}: {err}",
                                      new_mode=self.controller.mode, level="ERROR")
            done += 1
            if max_cycles is not None and done >= max_cycles:
                break
            # sleep for the rest of the poll period
            time.sleep(max(0.0, self.poll_seconds() - (time.time() - started)))

    # ---- shutdown -------------------------------------------------------

    def cleanup(self):
        """Remove nft rules and the tc tree. Each step is tried even if the other fails."""
        for name, func in (("M4 nft cleanup", self.b.nft_cleanup),
                           ("M3 tc cleanup", self.b.tc_cleanup)):
            try:
                _check(func(), name)
                self.decisions.record(f"{name} done")
            except Exception as err:
                self.decisions.record(f"{name} failed: {err}", level="ERROR")


def _mbps(usage, key):
    value = usage.get(key, 0.0) if isinstance(usage, dict) else 0.0
    return round(value, 2) if isinstance(value, (int, float)) else 0.0


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _sigterm_to_ctrl_c(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Adaptive Bandwidth Manager")
    parser.add_argument("--policy", default="policy.yaml", help="policy file (default policy.yaml)")
    parser.add_argument("--log", default="decisions.log", help="decision log file")
    parser.add_argument("--mock", action="store_true",
                        help="use mocks/ instead of M2/M3/M4 (no root, simulated traffic)")
    parser.add_argument("--no-dashboard", action="store_true", help="do not start the dashboard")
    parser.add_argument("--port", type=int, default=5000, help="dashboard port")
    parser.add_argument("--cycles", type=int, default=None,
                        help="stop after this many cycles (testing)")
    parser.add_argument("--poll", type=float, default=None,
                        help="override poll_seconds (testing)")
    args = parser.parse_args(argv)

    try:
        backends = load_backends(args.mock)
    except ImportError as err:
        print(f"Cannot find a teammate's module: {err}\n"
              "Run from the repo root, or try  python3 main.py --mock  to test M5 alone.")
        return 1

    manager = Manager(args.policy, backends, log_path=args.log, poll_override=args.poll)
    signal.signal(signal.SIGTERM, _sigterm_to_ctrl_c)

    started = False
    try:
        manager.start()
        started = True
        manager.start_watcher()
        if not args.no_dashboard:
            manager.start_dashboard(port=args.port)
        manager.decisions.record("manager running, press Ctrl+C to stop")
        manager.run_loop(max_cycles=args.cycles)
    except KeyboardInterrupt:
        print()
        manager.decisions.record("Ctrl+C received, shutting down")
    except Exception as err:
        manager.decisions.record(f"start-up failed: {type(err).__name__}: {err}", level="ERROR")
        manager.cleanup()        # undo whatever was half applied
        return 1
    if started:
        manager.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
