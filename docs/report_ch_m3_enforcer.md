# Chapter: The tc Enforcer (M3)

## 1. Role in the system

The policy says *what* the sharing should look like. M3 turns that into something the kernel enforces. Every packet that leaves the gateway towards the clients goes through the tree M3 builds on `v-lan-gw`. That tree decides which packet goes next, how fast each class and each client may send, and which packets wait.

M3 sits between three modules:

- **M2** gives it the validated policy (`load_policy`), including the derived class and client numbers.
- **M4** stamps each packet with a mark `0xcnn` (class *c*, client *nn*) using nftables. M3's filters read that mark.
- **M5** calls `apply_policy` at start-up and after each policy reload, `update_class` when it lends or restores bandwidth, and `cleanup` at shutdown.

We shape only the gateway's egress on the LAN side because tc can only shape outgoing traffic, and the problem we solve is downloads (server to client).

## 2. Background

### 2.1 Queueing disciplines and classes

Linux attaches a *queueing discipline* (qdisc) to every interface. The default sends packets first-in first-out as fast as the link allows. A *classful* qdisc instead holds a tree of *classes*. *Filters* sort each packet into a leaf class, and the qdisc decides which leaf may send next.

### 2.2 HTB (Hierarchical Token Bucket)

Every HTB class has two numbers:

- **rate**: the bandwidth the class is guaranteed.
- **ceil**: the most it may use by borrowing unused bandwidth from its parent.

A class under its rate may always send. A class between rate and ceil may send only if an ancestor has spare tokens to lend. A class at its ceil must wait. When several classes want to borrow, the one with the lower **prio** number is served first. HTB applies prio only at the leaves (`tc class show` doesn't even print prio for inner classes), so our leaves repeat their class's prio.

This gives us both properties we need. A call's class always gets its guaranteed rate, however big the download. And when no call is active, the download may borrow up to its ceil, so the link isn't wasted.

In the motorway analogy, HTB gives each lane a guaranteed width (rate) and a maximum width it may widen to (ceil) when neighbouring lanes are empty.

### 2.3 fq_codel

HTB decides *how much* each leaf may send. Inside a leaf, packets would still wait in one long FIFO, so one TCP flow filling the buffer would delay every other flow in that leaf (bufferbloat). **fq_codel** fixes that inside each leaf:

- **fq** (fair queueing) hashes each flow into its own small queue and serves them in turn, so one flow can't hog the leaf.
- **CoDel** (controlled delay) watches how long packets sit in the queue. If it stays above 5 ms for 100 ms, CoDel drops packets so TCP slows down before a large queue builds.

In the analogy, fq_codel is fair queueing inside a lane: one car can't block the lane.

## 3. Design

### 3.1 The tree

```
1:     htb root qdisc, "default f0": packets matching no filter go to 1:f0
└─ 1:1   total link                rate 20 mbit   ceil 20 mbit
   ├─ 1:10  realtime               rate 6 mbit    ceil 20 mbit   prio 1
   │   ├─ 1:101  10.0.0.2          rate 2 mbit    ceil 10 mbit   prio 1  + fq_codel   <- mark 0x101
   │   ├─ 1:102  10.0.0.3          rate 2 mbit    ceil 10 mbit   prio 1  + fq_codel   <- mark 0x102
   │   └─ 1:103  10.0.0.4          rate 2 mbit    ceil 10 mbit   prio 1  + fq_codel   <- mark 0x103
   ├─ 1:20  bulk                   rate 2 mbit    ceil 12 mbit   prio 3   (20 when LENT)
   │   ├─ 1:201  10.0.0.2          rate 667 kbit  ceil 10 mbit   prio 3  + fq_codel   <- mark 0x201
   │   ├─ 1:202  10.0.0.3          rate 667 kbit  ceil 10 mbit   prio 3  + fq_codel   <- mark 0x202
   │   └─ 1:203  10.0.0.4          rate 667 kbit  ceil 10 mbit   prio 3  + fq_codel   <- mark 0x203
   └─ 1:f0  default                rate 1 mbit    ceil 20 mbit   prio 4  + fq_codel   <- mark 0
```

| Node | rate | ceil | prio |
|---|---|---|---|
| Root class `1:1` | `total_mbps` | `total_mbps` | none |
| Class `1:c0` | `min_mbps` | `normal_max_mbps` (equals `max_mbps` if not set) | `priority` |
| Leaf `1:cnn` | max(`min_mbps` / clients, 100 kbit) | client `limit_mbps` (at least the rate) | class prio |
| Default `1:f0` | 1 mbit | `total_mbps` | lowest priority + 1 (at most 7) |

**Classification.** M4 sets the packet mark in nftables before the packet reaches the egress queue. One `fw` filter per leaf maps mark `0xcnn` to class `1:cnn`. A packet with mark 0 matches no filter and falls into `1:f0` because of `default f0`.

**Numbering.** Class numbers are written in hex (`1:10`, `1:20`) because tc class IDs are always hex. Marks are written with an explicit `0x` prefix so the same digits mean the same number in nftables and tc. Mixing decimal and hex was the risk the guide warned about most, so the numbering lives in three small functions (`class_id`, `leaf_id`, `mark`). A test also checks that our filter marks are exactly the marks M2's validator and M4's `nft.py` compute.

### 3.2 Building and rebuilding: `apply_policy`

`apply_policy` first works out the full list of tc commands from the policy. This planning step is pure Python, so it is unit-tested without root. It then deletes the old root qdisc, which removes the whole old tree in one step, and runs the commands in order: root qdisc, classes, leaves, fq_codel qdiscs, filters.

It is safe to call repeatedly, which matters because M5 calls it again on every policy reload. If any command fails, M3 deletes the half-built tree and raises an error containing tc's message. A partial tree would shape traffic in surprising ways, so it's never left behind. M5 then re-applies the previous policy.

Bulk always starts at `normal_max_mbps`. M5 relies on this: after any apply it sets its own mode back to NORMAL without sending a tc command.

### 3.3 Live change: `update_class`

M5 lends bandwidth by raising the bulk ceiling from 12 to 20 Mbit and restores it by lowering it again:

```
tc class change dev v-lan-gw parent 1:1 classid 1:20 htb rate 2000kbit ceil 20000kbit prio 3
```

`tc class change` alters a class in place. Queued packets stay and TCP connections continue; only the shaping parameters change. tc rejects the change unless parent, classid and prio are repeated, so M3 remembers them from `apply_policy`. If the class's guaranteed rate changes, the leaf rates are adjusted too. A lock protects the stored tree, because M5's control loop and M2's policy watcher run in different threads.

### 3.4 Fallback for minimal kernels

Some kernels ship without the `sch_fq_codel` or `cls_fw` modules. M3 recognises tc's error ("qdisc kind is unknown", "classifier not found"), switches to a fallback, and rebuilds the tree:

- leaves use `pfifo` instead of `fq_codel`
- classification uses M3's own nftables table, which copies the mark into the packet's priority field (`meta mark 0x201 meta priority set 1:201`). HTB sends a packet whose priority names one of its leaves straight into that leaf, with no tc filter.

The marks and leaves stay the same, so M4 and M5 don't notice any difference. The active mode is reported in `get_tc_stats()`.

A first attempt used `u32 match mark` filters. tc accepted them, but on a kernel built without `CONFIG_CLS_U32_MARK` the mark was ignored and a real download was counted in the realtime leaf `1:101`. M4's nft counters showed the mark itself was right, so we replaced that approach. The lesson: a configuration is only correct once real traffic proves it.

### 3.5 Statistics and cleanup

`get_tc_stats` reads `tc -s class show` and returns bytes, packets, drops and overlimits for every class, leaf, the default class and the total link. On Ubuntu 24.04 (iproute2 6.1), `tc -j class show` ignores the JSON flag for HTB and prints text. The guide expected JSON, so M3 parses JSON when it gets it and the text format otherwise. `cleanup` deletes the root qdisc. "Nothing to delete" counts as success, so Ctrl+C after a failed start, or a second cleanup, doesn't produce an error.

## 4. Testing

**Unit tests (no root, 30 tests).** `run_tc` is replaced by a fake that records commands and can be told to fail. The tests check:

- the commands for `policy.yaml` against the Team Guide's hand-written tree
- hex IDs and `0x` marks, and agreement with M2's and M4's numbering
- units: `667kbit`, never `Mbps`
- the 100 kbit leaf floor, ceil >= rate, and prio clamped to 0..7
- delete-before-build and repeated apply
- rollback after a failed command, with tc's message in the error
- the exact `tc class change` command, unknown class, ceil < rate, and tc refusing (the stored state is unchanged)
- repeated cleanup, and real errors still raised
- both statistics formats
- the fallbacks: fq_codel → pfifo, fw → nft-priority, and no fallback for other errors
- M5's real `AdaptiveController` driving our `update_class`: bulk goes 12 -> 20 after 3 idle cycles and back to 12 on the first active cycle

**Real-kernel test (root).** In a throwaway namespace with a veth pair, the test builds the tree, checks it with `tc class show` and `tc filter show`, changes the bulk ceiling live, reads statistics, rebuilds, and runs cleanup twice. We also ran the HTB part of this against a real kernel while developing: the tree built, rebuilt over itself, lent and restored the bulk ceiling, `get_tc_stats` parsed the real 6.1 text output, and cleanup ran three times without error.

**Lab checks (Team Guide).** We ran the whole system in M1's namespace lab with real iperf3 traffic, on a kernel without fq_codel/fw (so with the fallback). Recorded data is in `docs/recorded_run/`. Repeat these on the Ubuntu VM for the final report.

| Check | Expected | Result |
|---|---|---|
| `tc -s class show` during an iperf3 download to c1 | bytes grow in `1:201` only | ✓ 6.3 MB in `1:201`, `1:101` unchanged |
| One download alone | stops at the client limit (~10 Mbit/s) | ✓ 9.97 Mbit/s (S2) |
| Three clients downloading | share evenly | ✓ 6.63 / 6.64 / 6.63 Mbit/s (S3) |
| `update_class('bulk', 2, 20)` during two downloads | rate changes, iperf3 doesn't stall | ✓ ~6 + 6 → ~10 + 10 Mbit/s with no interruption (S4) |
| Call during a full download | call protected | ✓ jitter 0.03 ms, 0 % loss, vs 0.97 ms on the baseline |
| `cleanup` (Ctrl+C / SIGTERM of `main.py`) | `tc qdisc show` back to the original qdisc | ✓ `qdisc noqueue 0: root` |

## 5. Limitations

- **Per-class client limits.** A client's limit applies inside each class, not as one total. With a 10 Mbit limit, a client could get up to 10 in realtime plus 10 in bulk at the same time. A per-client total would need a client-first tree (client above class) or policing, which would make the class-level lending harder.
- **Download only.** Ingress traffic can't be shaped directly. Shaping uploads would need an IFB device on the server-side interface.
- **Static leaf rates.** The class guarantee is split evenly between all configured clients, whether or not they're active. HTB's borrowing makes up for idle clients within the class ceiling.
- **10 or more classes.** M4 writes the class digit of the mark in decimal, while M2 and M3 use hex, as the guide says. The two agree for classes 1 to 9.

## 6. Summary

M3 turns the YAML policy into an HTB tree with fq_codel leaves. HTB guarantees each class and client its share and lets idle bandwidth be borrowed. fq_codel keeps queues short and fair inside each leaf. The tree can be rebuilt at any time and its ceilings changed live without interrupting traffic, and both happen when M5 reloads a policy or lends bandwidth. Cleanup always leaves the interface as it was.
