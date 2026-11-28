#!/usr/bin/env bash
# =============================================================================
# testbed/teardown.sh  -  M1: remove the lab built by setup_ns.sh
#
# Run with:  sudo ./teardown.sh          (or --quiet to print less)
#
# Safe to run any number of times: anything that is already gone is skipped.
# It does NOT stop on the first error (no "set -e"); it tries every step and
# reports how many failed at the end.
# =============================================================================

QUIET=0
[[ "${1:-}" == "--quiet" ]] && QUIET=1
NAMESPACES=(gw sw srv c1 c2 c3)
PID_DIR=/run/bwm-testbed      # where traffic.py keeps iperf3 server pid files

say() { [[ $QUIET -eq 1 ]] || echo "[teardown] $*"; }

if [[ $EUID -ne 0 ]]; then
    echo "[teardown] ERROR: must run as root:  sudo $0" >&2
    exit 1
fi

errors=0
existing=" $(ip netns list 2>/dev/null | awk '{print $1}' | tr '\n' ' ') "

for ns in "${NAMESPACES[@]}"; do
    if [[ "$existing" != *" $ns "* ]]; then
        say "$ns: not present, skipping"
        continue
    fi

    # Stop programs still running inside the namespace (iperf3, ping, main.py).
    # A namespace with live processes is not freed until they exit.
    pids=$(ip netns pids "$ns" 2>/dev/null)
    if [[ -n "$pids" ]]; then
        say "$ns: stopping processes $pids"
        kill $pids 2>/dev/null
        sleep 0.5
        pids=$(ip netns pids "$ns" 2>/dev/null)
        [[ -n "$pids" ]] && kill -9 $pids 2>/dev/null
    fi

    # Deleting a namespace also deletes the veth ends inside it (and so their peers).
    if ip netns del "$ns" 2>/dev/null; then
        say "$ns: deleted"
    else
        echo "[teardown] warning: could not delete namespace $ns" >&2
        errors=$((errors + 1))
    fi
done

# Host end of the management link. Normally it vanished with gw; this is a fallback.
if ip link show v-mgmt >/dev/null 2>&1; then
    ip link del v-mgmt 2>/dev/null && say "v-mgmt: deleted" || errors=$((errors + 1))
fi

rm -rf "$PID_DIR"

if [[ $errors -gt 0 ]]; then
    echo "[teardown] finished with $errors error(s)" >&2
    exit 1
fi
say "done, lab removed"
exit 0
