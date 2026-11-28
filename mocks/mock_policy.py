"""Mock of M2's policy loader and watcher (no validation beyond the basics)."""

import os
import time

import yaml


class PolicyError(Exception):
    pass


def load_policy(path):
    try:
        with open(path) as f:
            policy = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as err:
        raise PolicyError(f"cannot read {path}: {err}")
    if not isinstance(policy, dict) or "classes" not in policy:
        raise PolicyError(f"{path}: 'classes' section is missing")
    # the one derived field M5 relies on (Team Guide 4.2)
    for cfg in policy["classes"].values():
        cfg.setdefault("normal_max_mbps", cfg.get("max_mbps"))
    policy.setdefault("poll_seconds", 2)
    policy.setdefault("clients", [])
    policy.setdefault("adaptive", {})
    return policy


def watch_policy(path, on_change, interval=1.0, stop_event=None):
    """Poll the file's modified time; call on_change(policy) for valid new versions."""
    import shared_state
    last_mtime = os.path.getmtime(path)
    while stop_event is None or not stop_event.is_set():
        time.sleep(interval)
        try:
            mtime = os.path.getmtime(path)
            if mtime == last_mtime:
                continue
            last_mtime = mtime
            on_change(load_policy(path))
        except PolicyError as err:
            shared_state.update(policy_error=str(err))   # keep the old policy running
        except Exception as err:                          # never let the watcher die
            print(f"[mock watcher] {err}")
