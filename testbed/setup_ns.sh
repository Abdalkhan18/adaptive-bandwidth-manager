#!/usr/bin/env bash
# =============================================================================
# testbed/setup_ns.sh  -  M1: build the Adaptive Bandwidth Manager lab
#
# Run with:  sudo ./setup_ns.sh
#
# Topology (every box is a Linux network namespace):
#
#    c1 10.0.0.2 --\
#    c2 10.0.0.3 ---- sw (bridge br0) ---- gw ---------------- srv
#    c3 10.0.0.4 --/                   10.0.0.1      192.168.100.1   192.168.100.2
#                                  (v-lan-gw)       (v-srv-gw)        (+ .3, .4)
#                                         |
#                     host 172.16.0.1 -- gw 172.16.0.2   (management link, dashboard)
#
# Downloads travel srv -> gw -> v-lan-gw -> sw -> client. The bandwidth manager
# (M3/M4/M5) shapes the egress of v-lan-gw, so that is the interface we care about.
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENTS=(c1 c2 c3)

info() { echo "[setup] $*"; }
die()  { echo "[setup] ERROR: $*" >&2; exit 1; }

# If any command fails, say where, so the student knows what broke.
trap 'echo "[setup] FAILED at line $LINENO: $BASH_COMMAND" >&2' ERR

# ---------------------------------------------------------------- pre-checks
[[ $EUID -eq 0 ]] || die "must run as root:  sudo $0"
for cmd in ip ethtool sysctl ping; do
    command -v "$cmd" >/dev/null 2>&1 || die "'$cmd' not found (sudo apt install iproute2 ethtool iputils-ping)"
done

# Always start from a clean state (guide: "Run teardown before setup").
"$HERE/teardown.sh" --quiet

# Run a command inside a namespace:  nsx <ns> <command...>
nsx() { local ns="$1"; shift; ip netns exec "$ns" "$@"; }

# Create a veth pair whose two ends are placed straight into two namespaces.
#   veth <ns_a> <if_a> <ns_b> <if_b>
veth() { ip link add "$2" netns "$1" type veth peer name "$4" netns "$3"; }

# Turn off segmentation/receive offloads. With them on, the kernel moves
# 64 KB "super packets" around, which makes tc shaping and byte counts inaccurate.
no_offload() { nsx "$1" ethtool -K "$2" tso off gso off gro off >/dev/null 2>&1 || info "warning: could not change offloads on $1/$2"; }

# ---------------------------------------------------------------- namespaces
info "creating namespaces: gw sw srv ${CLIENTS[*]}"
for ns in gw sw srv "${CLIENTS[@]}"; do
    ip netns add "$ns"
    nsx "$ns" ip link set lo up
    # No IPv6: keeps router-solicitation noise out of the byte counters.
    nsx "$ns" sysctl -qw net.ipv6.conf.all.disable_ipv6=1
    nsx "$ns" sysctl -qw net.ipv6.conf.default.disable_ipv6=1
done

# ---------------------------------------------------------------- switch (sw)
info "building switch: bridge br0 in sw"
nsx sw ip link add br0 type bridge
nsx sw ip link set br0 up

# gateway LAN port <-> switch
veth gw v-lan-gw sw v-lan-sw
nsx sw ip link set v-lan-sw master br0
nsx sw ip link set v-lan-sw up

# ---------------------------------------------------------------- clients
i=2
for c in "${CLIENTS[@]}"; do
    info "client $c = 10.0.0.$i"
    veth "$c" "v-$c" sw "v-$c-sw"
    nsx "$c" ip addr add "10.0.0.$i/24" dev "v-$c"
    nsx "$c" ip link set "v-$c" up
    nsx "$c" ip route add default via 10.0.0.1
    nsx sw ip link set "v-$c-sw" master br0
    nsx sw ip link set "v-$c-sw" up
    no_offload "$c" "v-$c"
    no_offload sw "v-$c-sw"
    i=$((i + 1))
done
no_offload sw v-lan-sw

# ---------------------------------------------------------------- gateway (gw)
info "gateway LAN side 10.0.0.1 (v-lan-gw)"
nsx gw ip addr add 10.0.0.1/24 dev v-lan-gw
nsx gw ip link set v-lan-gw up

info "gateway <-> server link 192.168.100.0/24"
veth gw v-srv-gw srv v-srv
nsx gw ip addr add 192.168.100.1/24 dev v-srv-gw
nsx gw ip link set v-srv-gw up

# ---------------------------------------------------------------- server (srv)
# .2 is the main server address. .3 and .4 are extra addresses so that three
# iperf3 servers can all listen on port 5201 (one per client) at the same time;
# one iperf3 server can only run one test at a time (scenario S3 needs three).
nsx srv ip addr add 192.168.100.2/24 dev v-srv
nsx srv ip addr add 192.168.100.3/24 dev v-srv
nsx srv ip addr add 192.168.100.4/24 dev v-srv
nsx srv ip link set v-srv up
nsx srv ip route add 10.0.0.0/24 via 192.168.100.1

# ---------------------------------------------------------------- routing
info "enabling IPv4 forwarding in gw"
nsx gw sysctl -qw net.ipv4.ip_forward=1

info "disabling offloads on the gateway and server"
no_offload gw v-lan-gw
no_offload gw v-srv-gw
no_offload srv v-srv

# ---------------------------------------------------------------- management link
# Lets the host browser reach the M2 dashboard at http://172.16.0.2:5000
info "management link: host 172.16.0.1 <-> gw 172.16.0.2"
ip link add v-mgmt type veth peer name v-mgmt-gw netns gw
ip addr add 172.16.0.1/30 dev v-mgmt
ip link set v-mgmt up
nsx gw ip addr add 172.16.0.2/30 dev v-mgmt-gw
nsx gw ip link set v-mgmt-gw up

trap - ERR

# ---------------------------------------------------------------- self-check
# One ping from every client to the server, and host -> gateway.
info "connectivity check"
fail=0
check() {  # check <ns> <target>
    if nsx "$1" ping -n -c 1 -W 1 "$2" >/dev/null 2>&1; then
        echo "   OK    $1 -> $2"
    else
        echo "   FAIL  $1 -> $2"; fail=1
    fi
}
for c in "${CLIENTS[@]}"; do check "$c" 192.168.100.2; done
check srv 10.0.0.2
if ping -n -c 1 -W 1 172.16.0.2 >/dev/null 2>&1; then echo "   OK    host -> 172.16.0.2"; else echo "   FAIL  host -> 172.16.0.2"; fail=1; fi

if [[ $fail -ne 0 ]]; then
    die "lab built but some pings failed (see above)"
fi
info "lab is ready. Next: sudo ./run_scenario.py baseline"
