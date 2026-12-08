# Chapter: The Classifier and Usage Monitor (M4)

## 1. Role in the system

The tc tree built by M3 has a separate queue for every class and client, but tc cannot tell on its own which packets belong where. M4 solves that, and also measures how much each client and class is using:

1. **Classification:** every packet passing through the gateway gets a mark `0xcnn` (class *c*, client *nn*). M3's tc filters read the mark and put the packet in leaf `1:cnn`.
2. **Measurement:** byte counters per client and per leaf, converted to Mbit/s. M5's controller reads class usage every cycle to decide whether a call is active, and the dashboard shows per-client usage.

Both are done with **nftables**, the Linux packet filter, in one table called `ip shaper`.

## 2. Classification

### 2.1 Where marking happens

Downloads travel `server → gateway → v-lan-gw → client`. tc shapes them when they leave `v-lan-gw`, so the mark has to be set before the packet reaches that queue. M4 therefore marks in the **forward** hook, which sees every packet routed through the gateway and runs before egress queueing. The marking chain runs at priority −150 and the counting chain at priority 0, so counting always sees the final mark.

### 2.2 The marking rules

For every rule in the policy and every client, M4 writes one rule per direction:

```
ip daddr 10.0.0.2 tcp sport 5201 meta mark 0 meta mark set 0x201   # download to client 1
ip saddr 10.0.0.2 tcp dport 5201 meta mark 0 meta mark set 0x201   # the reverse direction
ip daddr 10.0.0.3 udp sport 5202 meta mark 0 meta mark set 0x102   # call to client 2
```

| Design point | Reason |
|---|---|
| `ip daddr <client>` + `sport <port>` | a download comes *from* the server's port *to* the client. Getting this direction wrong (`dport`) is the classic bug: nothing would be marked |
| the reverse rule (`saddr` + `dport`) | the policy says a rule matches traffic to *or* from the port |
| `meta mark 0` before `meta mark set` | only unmarked packets are marked, so the first matching rule in the file wins |
| `proto: any` with a port | expands to one tcp and one udp rule, because a port match needs a protocol |
| rules with `ip:` | match that address: one client only, or a remote host combined with each client |
| marks written as `0x…` | tc class IDs are hexadecimal; writing marks in hex keeps both sides reading the same number (Team Guide 4.3) |

Packets that match no rule keep mark 0, match no tc filter, and fall into the default class `1:f0`.

### 2.3 Loading atomically

`apply_rules(policy)` builds the complete ruleset as text and loads it in **one** `nft -f -` call: create, delete and re-create the table, add both chains, then all rules. nftables applies a file as a single transaction, so the gateway never runs with half a ruleset, and re-applying after a policy change replaces everything cleanly. Invalid input is caught first by `checkRules`. On any error `apply_rules` prints the reason and returns `False`, which M5's `main.py` treats as a failed step.

## 3. Measurement

### 3.1 Counters

The second chain, `acct`, has one counter per client (`ip daddr <client> counter`) and one per leaf (`oifname "v-lan-gw" meta mark 0x201 counter`), plus one for mark 0 (the default class). Restricting the leaf counters to packets leaving through `v-lan-gw` counts only traffic going to the clients, not the reverse direction that carries the same mark.

### 3.2 From bytes to Mbit/s

`get_usage()` and `get_class_usage()` run `nft -j list table ip shaper`, walk the JSON to find each counter's byte total, and compare it with the previous reading:

```
rate (Mbit/s) = (bytes now − bytes before) × 8 / seconds elapsed / 1 000 000
```

| Detail | Why |
|---|---|
| first reading returns 0 | a rate needs two readings; M5 ignores this first sample |
| average of the last two rates | smooths one-off spikes so the controller does not react to noise |
| negative difference treated as a restart | re-applying the rules resets the counters; this avoids a negative rate |
| class usage = sum of its leaves | e.g. bulk = 0x201 + 0x202 + 0x203; `default` = mark 0 |
| nft error → `{}` | M5 skips that cycle instead of acting on bad data |

## 4. Testing

`tests/test_classify.py` (no root unless stated):

- **Rule generation:**
  - mark numbering
  - the download direction (`sport` towards the client, `dport` back)
  - every rule only marking unmarked packets
  - `any` becoming tcp + udp
  - remote-IP and single-client rules
  - the accounting rules
  - `checkRules`
  - the whole ruleset loaded in one `nft -f` call with marking before counting
  - failures returning `False`
- **Measurement** with a fake `nft` and clock:
  - the first sample is 0
  - 10 and 2 Mbit/s of traffic come out as exactly 10.0 and 2.0
  - averaging over the last two readings
  - a counter reset never gives a negative rate
  - an nft failure gives `{}`
  - re-applying the rules resets the history
- **Real nftables (root):** M4's generated ruleset is loaded into a real kernel in a throwaway namespace, re-applied, and read back through M4's own parser (every client and leaf counter found), then removed by `cleanup()`.
- **With M5:** `tests/test_with_real_m4.py` runs M5's controller on M4's real code with a fake `nft`.

## 5. Accuracy

The Team Guide asks for `get_usage()` to match iperf3's own figure within about 10%. We measured it in the lab with a 30-second download to c1 and a 2 Mbit/s fake call to c2 running at the same time, comparing M4's numbers (read through the dashboard API, exactly as the controller sees them) with iperf3's per-second reports, over 20 steady one-second samples:

| Flow | iperf3 | M4 | Difference |
|---|---|---|---|
| Download to c1 | 9.54 Mbit/s | 9.87 Mbit/s | **+3.5 %** |
| Call to c2 | 2.00 Mbit/s | 2.04 Mbit/s | **+2.2 %** |

Both are well inside the target. M4 reads slightly *higher* for a known reason: nftables counts whole IP packets, headers included, while iperf3 reports only the data it delivered (goodput). For a 1500-byte packet, the 40 bytes of IP and TCP headers are about 2.7%, which accounts for most of the difference. With other traffic in the lab, the classification was also confirmed directly: a download to client 1 increased only the `0x201` counter, and tc counted the same bytes only in leaf `1:201`.

## 6. Limitations

- **Averaging adds a short delay.** After a call ends, realtime usage reads about half for one more cycle, so M5 lends after roughly four quiet cycles instead of three. Starting calls are still seen in the first cycle.
- **Ten or more classes.** `makeMark()` writes the class number with `str()`, which is decimal, while M2 and M3 write it in hex. They agree for classes 1–9 (our policy has two). Supporting ten or more classes needs `f"{c:x}"`.
- **Only IPv4.** The table is `ip shaper`; IPv6 traffic would need an `ip6` or `inet` table.
- **Port-based classification.** Traffic is identified by port and address, not by inspecting content, so an application on an unexpected port lands in the default class.

## 7. Summary

M4 connects the policy to the kernel's queues. Its marks tell M3's tc tree exactly which queue every packet belongs in, and its counters tell M5 what is happening on the link. The ruleset is loaded atomically, the direction of every rule is matched to how downloads actually flow, and the usage figures are within 4% of iperf3's own measurements.
