# M4: Classifier and usage monitor

M4 stamps every packet with a mark that says which class and which client it belongs to (so M3's tc tree can put it in the right queue), and counts bytes, which it turns into Mbit/s per client and per class for M5's controller.

## Files

```
classify/
  nft.py              apply_rules(policy), cleanup()
  monitor/usage.py    get_usage(), get_class_usage()
tests/
  test_classify.py    17 tests without root + 1 real-nftables test (root)
```

## Interface (Team Guide 4.4)

| Function | What it does |
|---|---|
| `apply_rules(policy)` | Builds the whole ruleset as text and loads it in one step with `nft -f -` (delete and recreate table `ip shaper`). Returns `True`/`False`. |
| `get_usage() -> {'10.0.0.2': 4.2}` | Mbit/s per client over the last interval. |
| `get_class_usage() -> {'realtime': 0.3, 'bulk': 11.8, 'default': 0.0}` | Mbit/s per class = sum of its client leaves; `default` = unmarked traffic. |
| `cleanup()` | `nft delete table ip shaper`. |

## The ruleset

| Chain | Hook, priority | Job |
|---|---|---|
| `mark_pkts` | forward, −150 | Set `meta mark 0xcnn` (class *c*, client *nn*, Team Guide 4.3) |
| `acct` | forward, 0 (after marking) | One counter per client (`ip daddr`) and per leaf (`meta mark`), plus mark 0 |

```
ip daddr 10.0.0.2 tcp sport 5201 meta mark 0 meta mark set 0x201   # download to client 1
ip saddr 10.0.0.2 tcp dport 5201 meta mark 0 meta mark set 0x201   # the reverse direction
oifname "v-lan-gw" meta mark 0x201 counter                         # bytes in leaf 1:201
```

- **Direction:** downloads flow server → client, so towards the client the rule matches `sport`; the opposite direction uses `dport`.
- **`meta mark 0`:** only unmarked packets are marked, so the first rule in the file wins.
- **`proto: any` with a port:** becomes one tcp and one udp rule.
- **Rules with `ip:`** match that address: either one client only, or a remote host.
- **`oifname "v-lan-gw"`** in the leaf counters counts only traffic going out to the clients.

## Measuring

`nft -j list table ip shaper` gives every counter's byte total as JSON. For each counter:

```
rate (Mbit/s) = (bytes now − bytes before) × 8 / seconds elapsed / 1 000 000
```

averaged over the last two readings to smooth spikes. The first reading after `apply_rules` is 0, because a rate needs two readings. A counter that went backwards (rules re-applied) is treated as starting from 0. If `nft` fails, both functions return `{}`.

## Tests

`python3 -m unittest tests.test_classify -v`

- **Rules:**
  - mark numbering
  - download direction (`sport` towards the client, `dport` back)
  - first rule wins
  - `any` becomes tcp + udp
  - remote-IP rules and one-client rules
  - accounting rules
  - `checkRules`
  - the whole ruleset loads in one `nft -f` call, with marking before counting
  - failures return `False`
- **Usage:** first sample 0; rate formula (10 and 2 Mbit/s exactly); averaging of the last two readings; counter reset; nft failure gives `{}`; re-applying resets history.
- **Real nftables (root):** M4's generated ruleset loads into a real kernel and re-applies cleanly, M4's parser reads back every client and leaf counter, and cleanup removes the table.

## Measured accuracy (recorded run, `docs/recorded_run/`)

| | iperf3 | M4 | Difference |
|---|---|---|---|
| Download to c1 | 9.54 Mbit/s | 9.87 Mbit/s | +3.5 % |
| Call to c2 | 2.00 Mbit/s | 2.04 Mbit/s | +2.2 % |

These are averages over 20 one-second samples, inside the Team Guide's ±10 % target. M4 reads slightly higher because nftables counts whole IP packets (headers included), while iperf3 reports only the data it carried.

## Limits

- **Averaging:** after a call stops, realtime usage reads about half for one more cycle, so M5 lends after ~4 quiet cycles instead of 3.
- **Ten or more classes:** `makeMark()` writes the class number in decimal (`str(c)`), while M2 and M3 use hex. They agree for classes 1–9; for ten or more it should be `f"{c:x}"`.
- **Return values:** `apply_rules`/`cleanup` return `False` instead of raising; M5's `main.py` checks for that.
