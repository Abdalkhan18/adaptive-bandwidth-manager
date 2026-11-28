# M3: tc enforcer

M3 turns the policy into a real Linux traffic-control tree on the gateway's LAN interface (`v-lan-gw`), changes it live when M5's controller asks, and removes it on shutdown.

## Files

```
enforcer/
  __init__.py
  tc.py              the enforcer: apply_policy, update_class, get_tc_stats, cleanup (+ a small CLI)
  manual_tree.sh     the same tree typed out by hand (proof + demo fallback)
tests/
  test_tc.py         30 tests with a fake tc (no root) + 1 real-kernel test (root)
docs/
  README_M3.md                 this file
  report_ch_m3_enforcer.md     report chapter: HTB and fq_codel, the tree, results
  M3_presentation.md           slides, demo step 3, likely questions
```

## Interface (Team Guide 4.4)

| Function | What it does |
|---|---|
| `apply_policy(policy)` | Deletes the old root qdisc and builds the whole tree. Safe to call again and again. Bulk starts at `normal_max_mbps`. If any command fails, the half-built tree is removed and `TcError` is raised. Returns `True`. |
| `update_class(name, min_mbps, max_mbps)` | `tc class change` on one class (`realtime`, `bulk`, ... or `default`). Repeats parent, classid and prio, which tc requires. The flow keeps running. Raises `TcError` if tc refuses; M5 logs that and retries next cycle. |
| `get_tc_stats()` | Bytes, packets, drops, overlimits, rate and ceil for every class, its per-client leaves, the default class and the total. |
| `cleanup()` | Deletes the root qdisc. Running it when nothing is there is fine. |
| `run_tc(args)` | Runs `tc` and raises `TcError` containing tc's stderr. |

## The tree it builds (policy.yaml)

```
1:     htb qdisc, default f0
1:1    total link        rate 20mbit    ceil 20mbit
 |- 1:10 realtime       rate 6mbit     ceil 20mbit   prio 1
 |    |- 1:101 .. 1:103 rate 2mbit     ceil 10mbit   prio 1   + fq_codel   <- marks 0x101..0x103
 |- 1:20 bulk           rate 2mbit     ceil 12mbit   prio 3   (M5 raises ceil to 20 when lending)
 |    |- 1:201 .. 1:203 rate 667kbit   ceil 10mbit   prio 3   + fq_codel   <- marks 0x201..0x203
 '- 1:f0 default        rate 1mbit     ceil 20mbit   prio 4   + fq_codel   <- mark 0 (ping, etc.)
```

Formulas (Team Guide): class rate = `min_mbps`, ceil = `max_mbps` (bulk starts at `normal_max_mbps`), prio = `priority`. Leaf rate = max(class min / number of clients, 100 kbit), ceil = client limit, same prio, fq_codel underneath. Default class: 1 mbit, ceil = total, lowest priority.

## Using it by hand (inside the gateway, from the repo root)

```bash
sudo ip netns exec gw python3 -m enforcer.tc apply policy.yaml --dry-run   # print the tc commands only
sudo ip netns exec gw python3 -m enforcer.tc apply policy.yaml             # build the tree
sudo ip netns exec gw python3 -m enforcer.tc stats                         # table of bytes/drops per class and client
sudo ip netns exec gw python3 -m enforcer.tc set bulk 2 20                 # what M5 does when lending
sudo ip netns exec gw python3 -m enforcer.tc cleanup
sudo ip netns exec gw tc -s class show dev v-lan-gw                        # the raw view for the demo
```

In normal use you don't run these. `main.py` (M5) calls `apply_policy` at start and on every policy reload, `update_class` when lending or restoring, and `cleanup` on Ctrl+C.

## Tests

```bash
python3 -m unittest tests.test_tc -v                 # no root needed
sudo python3 -m unittest tests.test_tc -v            # in the lab VM: also builds the real tree in a temp namespace
```

The fake-tc tests check the exact commands against the Team Guide's tree, hex numbering, kbit units, the 100 kbit floor, ceil >= rate, prio clamping, rollback on failure, repeated apply/cleanup, both stats formats, and that our filter marks equal the marks M2's validator and M4's `nft.py` compute. One test drives M5's real `AdaptiveController` through our `update_class`.

## Fallback for kernels without fq_codel / fw

The guide's tree uses `fq_codel` leaves and `fw` filters, and that's what Ubuntu 24.04 uses. Some minimal kernels (cloud containers, for example) don't have those two modules. `apply_policy` then detects the missing module from tc's error, prints what it switches to, and rebuilds:

| Missing | Fallback | Effect |
|---|---|---|
| `sch_fq_codel` | `pfifo limit 100` per leaf | same shaping; no flow fairness or CoDel inside a leaf |
| `cls_fw` | **nft-priority**: M3's own table `ip m3_classify` sets `meta priority set 1:cnn` from mark `0xcnn` at postrouting | same leaves, same marks. HTB puts a packet whose priority names one of its leaves straight into that leaf, with no tc filter needed |

`get_tc_stats()['features']` and `python3 -m enforcer.tc stats` show which one is active. `cleanup()` also removes the `m3_classify` table.

**A lesson worth telling:** the first fallback tried was `u32 match mark`. tc accepted it, but the test kernel was built without `CONFIG_CLS_U32_MARK`, so the mark was silently ignored and every packet went to the first leaf. A real download landed in `1:101` (realtime) instead of `1:201`. Checking M4's nft counters showed M4's marks were right, so the filter was the problem. That's why every claim here is checked with real traffic, not just "tc accepted the command".

## tc quirks found while building this (none of them are in the guide)

1. **`tc -j class show` prints text on Ubuntu 24.04.** iproute2 6.1 ignores `-j` for HTB classes. `get_tc_stats()` uses the JSON when there is any and otherwise parses the text.
2. **`tc qdisc del ... root` fails when there is no tree** ("Cannot delete qdisc with handle of zero"). `cleanup()` and `apply_policy()` treat that as "already clean".
3. **Inner HTB classes don't show `prio`** once they have children. HTB only uses prio on leaves, which is why every leaf repeats its class's prio.
4. **HTB prio only goes from 0 to 7.** A policy priority above 7 is clamped to 7, and the default class gets the lowest one, capped at 7.
5. **"quantum of class ... is big" warnings** appear on stderr with exit code 0 at 20 Mbit. They're harmless and ignored; only a non-zero exit code is an error.
6. **`Mbps` is not a tc unit** (tc reads `mbps` as megaBYTES per second). All rates are written as whole `kbit`, e.g. 2/3 Mbit becomes `667kbit`.
7. **The first build after a module error must start clean.** A failed command leaves a half tree, so `apply_policy` deletes it before retrying or raising.

## Limits (say these in the report)

- A client's limit applies inside each class, not across classes: with 10 Mbit limits a client could get 10 in realtime plus 10 in bulk (Team Guide section 2).
- Only download (egress of `v-lan-gw`) is shaped. Uploads would need an IFB device.
- With 10 or more classes, M4's `makeMark()` writes the class number in decimal while M2 and M3 use hex (the guide's numbering). With our 2 classes they agree, and a test checks that.
