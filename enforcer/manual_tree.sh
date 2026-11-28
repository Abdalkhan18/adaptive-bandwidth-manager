#!/bin/bash
# enforcer/manual_tree.sh  (M3) - the tc tree typed out by hand (Team Guide, M3 step 2).
#
# Proves the commands work on this machine before trusting the Python code,
# and is a fallback for the demo. Builds the example tree for policy.yaml
# (2 classes x 3 clients). enforcer/tc.py generates exactly these commands:
#     python3 -m enforcer.tc apply policy.yaml --dry-run
#
# Run inside the gateway:   sudo ip netns exec gw ./enforcer/manual_tree.sh
# Remove it again:          sudo ip netns exec gw tc qdisc del dev v-lan-gw root
set -e
IF=${1:-v-lan-gw}

tc qdisc del dev $IF root 2>/dev/null || true
tc qdisc add dev $IF root handle 1: htb default f0                         # unmatched -> 1:f0 (hex!)
tc class add dev $IF parent 1:  classid 1:1  htb rate 20mbit ceil 20mbit    # whole link

tc class add dev $IF parent 1:1 classid 1:10 htb rate 6mbit ceil 20mbit prio 1   # realtime
tc class add dev $IF parent 1:1 classid 1:20 htb rate 2mbit ceil 12mbit prio 3   # bulk (normal_max)
tc class add dev $IF parent 1:1 classid 1:f0 htb rate 1mbit ceil 20mbit prio 4   # default

for nn in 01 02 03; do                                   # clients 10.0.0.2, .3, .4
  tc class add dev $IF parent 1:10 classid 1:1$nn htb rate 2mbit   ceil 10mbit prio 1
  tc class add dev $IF parent 1:20 classid 1:2$nn htb rate 667kbit ceil 10mbit prio 3
  tc qdisc add dev $IF parent 1:1$nn handle 1$nn: fq_codel
  tc qdisc add dev $IF parent 1:2$nn handle 2$nn: fq_codel
  tc filter add dev $IF parent 1: protocol ip prio 1 handle 0x1$nn fw flowid 1:1$nn
  tc filter add dev $IF parent 1: protocol ip prio 1 handle 0x2$nn fw flowid 1:2$nn
done
tc qdisc add dev $IF parent 1:f0 handle f0: fq_codel

echo "tree built on $IF:"
tc class show dev $IF

# Before M4 exists, mark a download to client 1 by hand so it lands in 1:201:
#   nft add table ip shaper
#   nft 'add chain ip shaper mark_pkts { type filter hook forward priority -150; policy accept; }'
#   nft add rule ip shaper mark_pkts ip daddr 10.0.0.2 tcp sport 5201 meta mark set 0x201
