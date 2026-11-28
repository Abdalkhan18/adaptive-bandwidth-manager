"""
Mock of M4's classifier and usage monitor.

It plays a fixed script, counted in control cycles (one get_class_usage() call
= one cycle), so runs are repeatable:

    call OFF for 6 cycles, call ON for 5, OFF for 6, ON for 4, then repeat.

Bulk always downloads as fast as the current mock tc ceiling allows, and the
fake video call uses 2 Mbps (like M1's iperf3 UDP test).
"""

from mocks import mock_tc

SCRIPT = [(6, False), (5, True), (6, False), (4, True)]
CALL_MBPS = 2.0
TOTAL_MBPS = 20

_cycle = 0
_first = True
_clients = []


def _call_on(cycle):
    period = sum(n for n, _ in SCRIPT)
    pos = cycle % period
    for length, on in SCRIPT:
        if pos < length:
            return on
        pos -= length
    return False


def apply_rules(policy):
    global _cycle, _first, _clients, TOTAL_MBPS
    _cycle = 0
    _first = True                     # like the real M4: counters reset -> first sample is 0
    _clients = [c["ip"] for c in policy.get("clients", [])]
    TOTAL_MBPS = policy.get("total_mbps", 20)


def get_class_usage():
    global _cycle, _first
    if _first:
        _first = False
        return {"realtime": 0.0, "bulk": 0.0, "default": 0.0}
    realtime = CALL_MBPS if _call_on(_cycle) else 0.0
    _cycle += 1
    bulk_ceil = mock_tc.ceilings.get("bulk", 12)
    bulk = min(bulk_ceil, TOTAL_MBPS - realtime) * 0.97   # a little protocol overhead
    return {"realtime": realtime, "bulk": round(bulk, 2), "default": 0.0}


def get_usage():
    # client 1 downloads, client 2 is on the call (same story as the M1 scenarios)
    usage = {ip: 0.0 for ip in _clients}
    if len(_clients) >= 1:
        usage[_clients[0]] = round(min(10, mock_tc.ceilings.get("bulk", 12)) * 0.97, 2)
    if len(_clients) >= 2 and _call_on(max(_cycle - 1, 0)):
        usage[_clients[1]] = CALL_MBPS
    return usage


def cleanup():
    pass
