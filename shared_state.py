"""
shared_state.py  (M5)

One small, thread-safe "notice board" that every part of the program can use.

    - The control loop WRITES to it with  update(**fields)  and  add_event(event).
    - The dashboard (M2) READS from it with  snapshot().

Why a lock?
    The control loop, the policy watcher and the Flask dashboard all run in
    different threads. Without a lock, the dashboard could read the dictionary
    while the control loop is halfway through changing it. The lock makes every
    read and write happen "all at once".

Why copies?
    snapshot() returns a deep copy, so the dashboard can do whatever it likes
    with the result without touching the real state. update() also copies what
    it receives, so the caller cannot change the stored state by accident later.
"""

import copy
import threading
import time

MAX_EVENTS = 50          # how many recent decision events the dashboard keeps

_lock = threading.Lock()


def _empty_state():
    """The starting state. Shape follows section 4.5 of the Team Guide."""
    return {
        "time": int(time.time()),
        "mode": "NORMAL",            # 'NORMAL' or 'LENT'
        "total_mbps": 0,
        "clients": {},               # '10.0.0.2': {'mbps': 4.2, 'limit_mbps': 10}
        "classes": {},               # 'bulk': {'mbps': 11.8, 'min': 2, 'ceil': 12}
        "events": [],                # [{'t': 1731750000, 'msg': '...'}]
        "policy_error": None,        # text shown in the dashboard error banner
    }


_state = _empty_state()


def update(**fields):
    """Set one or more top-level fields, e.g. update(mode='LENT', time=123)."""
    with _lock:
        for key, value in fields.items():
            _state[key] = copy.deepcopy(value)


def add_event(event, max_events=MAX_EVENTS):
    """Append one decision event ({'t': ..., 'msg': ...}); keep only the newest ones."""
    with _lock:
        _state["events"].append(copy.deepcopy(event))
        if len(_state["events"]) > max_events:
            # drop the oldest events from the front of the list
            del _state["events"][: len(_state["events"]) - max_events]


def snapshot():
    """Return a safe, independent copy of the whole state (used by the dashboard)."""
    with _lock:
        return copy.deepcopy(_state)


def get(key, default=None):
    """Read a single field (a copy of it)."""
    with _lock:
        return copy.deepcopy(_state.get(key, default))


def reset():
    """Go back to the empty starting state (handy in unit tests)."""
    global _state
    with _lock:
        _state = _empty_state()
