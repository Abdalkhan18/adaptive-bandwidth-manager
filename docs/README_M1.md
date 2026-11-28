# M1: Test Bed and Evaluation

M1 builds the lab that every other module runs in, generates the traffic, measures what happens every second, and turns the measurements into charts. If M1 is wrong, every result in the report is wrong, so the code favours being simple and checkable over being clever.

## Folder structure

```
bwmanager/                     (team repo, branch m1-testbed)
  testbed/
    setup_ns.sh        build the lab: 6 namespaces, links, IPs, routes, forwarding
    teardown.sh        remove the lab safely, any number of times
    traffic.py         iperf3 servers + bulk_download / fake_call / ping_probe
    run_scenario.py    run a scenario, write one CSV row per second + summary
    graphs.py          timeline charts and before/after comparison chart
    policies/          s5_static12.yaml, s5_static20.yaml, s5_adaptive.yaml (scenario S5)
  tests/
    test_testbed.py    unit tests, no root needed
  results/             created by run_scenario.py (CSV, JSON, PNG)
  docs/
    M1_report_chapter.md      report chapter: Experimental Setup and Results
    M1_presentation.md        demo script + likely instructor questions
    sample_run/               one real baseline run and a managed-path check (read NOTE.md)
  README_M1.md                this file
```

Only files under `testbed/`, `tests/test_testbed.py` and the M1 docs belong to M1. Nothing here edits another module's files.

## Installation

Ubuntu 24.04 (a VM is fine; WSL2 often lacks the tc modules).

```bash
sudo apt install -y iproute2 nftables iperf3 ethtool iputils-ping python3-venv
```

```bash
python3 -m venv venv && ./venv/bin/pip install pyyaml flask matplotlib
```

When apt asks whether iperf3 should start as a system daemon, answer **No**. M1 starts its own servers inside the `srv` namespace.

`run_scenario.py` and `traffic.py` use only the Python standard library, so they run under plain `sudo python3`. Only `graphs.py` needs matplotlib, and it does not need root.

## Running it

From inside `testbed/`:

```bash
sudo ./setup_ns.sh
```

```bash
sudo ./run_scenario.py baseline
```

```bash
python3 graphs.py ../results/baseline.csv
```

Later, once the manager runs in `gw` (M5's `main.py`):

```bash
sudo ./run_scenario.py managed
```

```bash
python3 graphs.py ../results/baseline.csv ../results/managed.csv
```

```bash
sudo ./teardown.sh
```

Other useful commands:

| Command | What it does |
|---|---|
| `./run_scenario.py --list` | show all scenarios |
| `sudo ./run_scenario.py three_clients` | S3: three downloads at once |
| `sudo ./run_scenario.py adaptive --tag static12` | S4/S5: label runs made with different policies (see below) |
| `sudo ./run_scenario.py adaptive --decisions /path/decisions.log` | read M5's log from somewhere other than the repo root |
| `sudo ./run_scenario.py managed --mode baseline` | force a mode |
| `sudo python3 traffic.py servers start` / `stop` / `status` | iperf3 servers by hand |
| `sudo python3 traffic.py bulk c1 10` | one 10 s download to c1, raw iperf3 output |
| `sudo python3 traffic.py call c2 10` | one 10 s fake call to c2 |
| `sudo python3 traffic.py ping c2 5` | ping the server from c2 for 5 s |

## The lab

```
 c1 10.0.0.2 --\
 c2 10.0.0.3 ---- sw (bridge br0) --[v-lan-sw | v-lan-gw]-- gw --[v-srv-gw | v-srv]-- srv
 c3 10.0.0.4 --/                          10.0.0.1      192.168.100.1     192.168.100.2 (.3 .4)
                                                |
                         host v-mgmt 172.16.0.1 -- v-mgmt-gw 172.16.0.2 (dashboard)
```

A namespace is a separate copy of Linux's network stack: its own interfaces, addresses and routing table. Six of them on one laptop behave like six machines. A veth pair is a virtual cable, and whatever enters one end comes out of the other.

Downloads flow `srv -> gw -> v-lan-gw -> sw -> client`. tc can only shape traffic leaving an interface, so the manager shapes the egress of `v-lan-gw`. That is also where the baseline puts its plain 20 Mbit limit.

## Scenarios

Each flow is `(kind, client, start second, length)`. You can add scenarios to the `SCENARIOS` dict in `run_scenario.py`, and `validate_scenario()` checks them before anything starts.

| Name | Guide | Mode | Length | Timeline |
|---|---|---|---|---|
| `baseline` | S1 | baseline | 60 s | ping c2 1-60, bulk c1 5-55, call c2 15-45 |
| `managed` | S2 | managed | 60 s | same as baseline |
| `three_clients` | S3 | managed | 40 s | bulk c1, c2, c3 all 3-36 |
| `adaptive` | S4, S5 | managed | 90 s | ping c2 1-90, bulk c1 **and c3** 2-88, call c2 30-60 (off, on, off) |

**Why two downloads in `adaptive`.** M3 gives every client its own leaf with `ceil = limit_mbps` (10 in our policy), so one download can never go above 10 Mbit/s. The controller moves the *bulk class* ceiling between 12 and 20, and with a single download that change would be invisible. With c1 and c3 both downloading, the bulk class shows about 12 Mbit/s in NORMAL (about 6 each) and about 20 in LENT (about 10 each, each at its own limit). c2 is the call client and doesn't download.

**S5, three policies.** The `adaptive` timeline is run three times, each with the manager started on a different policy from `testbed/policies/`. Run the manager from the repo root:

```bash
sudo ip netns exec gw ./venv/bin/python main.py --policy testbed/policies/s5_static12.yaml
```

```bash
sudo ./run_scenario.py adaptive --tag static12
```

Stop the manager with Ctrl+C, then repeat with `s5_static20.yaml` / `--tag static20` and `s5_adaptive.yaml` / `--tag adaptive`. The files differ only in the bulk ceilings: static12 is 12/12, static20 is 20/20, adaptive is 12 normal and 20 lent. When `normal_max_mbps` equals `max_mbps`, M5 logs "adaptive lending is OFF" and never changes the ceiling, so the two static runs really are static.

S6 (edit the YAML live) and S7 (invalid YAML) are checked by watching the dashboard while any scenario runs. M1 provides the traffic for them. M5's `decisions.log` shows a `policy reloaded` line with the time the change took effect.

**Modes.** `baseline` installs `tbf rate 20mbit burst 32kb latency 400ms` on `v-lan-gw` and removes it afterwards. It refuses to run if an HTB tree is already there, so it never deletes M3's tree. `managed` leaves tc alone and refuses to run unless an HTB tree is present, so you can't "measure the manager" by mistake while it is switched off.

## CSV structure

`results/<scenario>[_<tag>].csv` gets one row per second and is flushed to disk every second (`tail -f` works while it runs).

| Column | Meaning | Source |
|---|---|---|
| `time_s` | seconds since scenario start | runner clock |
| `scenario`, `mode` | which run this is | |
| `c1_mbps` `c2_mbps` `c3_mbps` | Mbit/s received by each client in that second | kernel byte counter of `v-cN` |
| `total_mbps` | sum of the three | |
| `call_mbps` | fake call throughput | iperf3 UDP report |
| `call_jitter_ms` | call jitter | iperf3 UDP report |
| `call_loss_pct` | % of call packets lost that second | iperf3 UDP report |
| `ping_rtt_ms` | average RTT of pings answered that second | ping |
| `ping_replies` | how many pings were answered that second | ping |
| `active` | flows running during that second | scenario timeline |
| `event` | flows starting or stopping at this second | scenario timeline |

An empty cell means "not measured", which is different from 0. Real rows from `docs/sample_run/baseline.csv`:

```
time_s,scenario,mode,c1_mbps,c2_mbps,c3_mbps,total_mbps,call_mbps,call_jitter_ms,call_loss_pct,ping_rtt_ms,ping_replies,active,event
5,baseline,baseline,0.0,0.004,0.0,0.005,,,,0.119,5,ping-c2,bulk-c1 start
6,baseline,baseline,19.711,0.003,0.0,19.714,,,,41.6,4,ping-c2 bulk-c1,
18,baseline,baseline,17.768,2.222,0.0,19.99,1.92,1.461,7.263,353.0,6,ping-c2 bulk-c1 call-c2,
```

Two more files sit next to it:

- `<name>_ping.csv` has every ping reply (`time_s, seq, rtt_ms, phase`). `phase` is `loaded` while a download runs, `drain` for 3 s after it ends (the queue is still emptying), and `idle` otherwise. The averages and the 95th percentile come from this file, not from the per-second averages.
- `<name>_summary.json` holds the report numbers: average Mbit/s per downloading client, call jitter and loss, idle and loaded RTT (average and p95), and ping loss.
- `<name>_decisions.csv` (managed runs only) lists every line M5 wrote to `decisions.log` during the run (`time_s, from, to, msg`), with times on the same clock as the CSV. The summary then also gets:

| Key | Meaning |
|---|---|
| `ctrl_mode_at_start` | NORMAL or LENT when the run started (from the last decision before it) |
| `ctrl_mode_changes` | how many NORMAL/LENT changes happened during the run |
| `restore_s` | seconds from `call-c2 start` to M5's `LENT -> NORMAL` (S4 "back to 12 within one cycle") |
| `lend_after_call_s` | seconds from `call-c2 stop` to M5's next `NORMAL -> LENT` |

`restore_s` is `null` when no restore happened during the call, e.g. with a static policy, or when bulk wasn't lent when the call began. M5 writes millisecond timestamps, and both programs use the same machine clock, so these times are exact to a few milliseconds. M5's own reaction is limited by its 2 s poll, though.

M5 is expected to restore within one or two poll cycles (M4 averages two readings). It should lend again about 4 cycles (about 8 s) after the call ends: 3 idle cycles, plus one cycle where the average still shows half the call. Report what you measure.

## What each file does

### setup_ns.sh
Builds the lab. It runs `teardown.sh` first so it always starts clean, and stops at the first failing command, printing the line number. Steps: create the namespaces; create the bridge `br0` in `sw`; connect each client and the gateway to it; give out addresses; add default routes (clients via 10.0.0.1, server back to 10.0.0.0/24 via 192.168.100.1); turn on `ip_forward` in `gw`; add the management link; switch offloads off. It finishes by pinging the server from every client and reports OK or FAIL for each.

Two things are worth knowing. Offloads (TSO, GSO, GRO) let the kernel pass 64 KB "super packets" around, which makes tc shaping and byte counts wrong, so they are switched off on every veth. The server also gets two extra addresses, `.3` and `.4`, because one iperf3 server can only run one test at a time. Giving each client its own server address lets three downloads all use port 5201 together (S3) and still match the `bulk` rule on port 5201 in `policy.yaml`. IPv6 is disabled in the lab so background IPv6 chatter does not show up in the byte counters.

### teardown.sh
Kills anything still running in each namespace (iperf3, ping, main.py), then deletes the namespaces. Deleting a namespace deletes its veth ends too. It skips what is already gone, carries on after an error, and exits 1 at the end if anything failed.

### traffic.py
| Function | What it does |
|---|---|
| `start_servers()` | starts iperf3 daemons in `srv`: 5201 on .2/.3/.4, plus 5202 and 5203 on .2. Stops old ones first and checks that each is really running |
| `stop_servers()` | kills them using their pid files in `/run/bwm-testbed` |
| `bulk_download(client, secs)` | `iperf3 -c ... -p 5201 -R`, a TCP download (`-R` makes the server send) |
| `fake_call(client, secs)` | `iperf3 -u -b 2M -p 5202 -R`, 2 Mbit/s UDP. The client is the receiver, so it reports jitter and loss |
| `ping_probe(client, secs)` | `ping -i 0.2`, five probes a second |
| `parse_iperf_line(line)` | turns one per-second iperf3 line into numbers; ignores headers and final summary lines |
| `parse_ping_line(line)`, `parse_ping_summary(line)` | the same for ping |
| `check_client`, `check_secs` | input checks; raise `TrafficError` with a clear message |

The traffic functions return the running process right away instead of waiting, so a scenario can run several flows at once. Each tool runs under `stdbuf -oL` (and iperf3 with `--forceflush`) so its reports arrive line by line in real time.

### run_scenario.py
| Function | What it does |
|---|---|
| `validate_scenario()` | rejects bad modes, durations, client names and overlapping flows before touching the network |
| `apply_baseline()` / `remove_baseline()` | add or remove the dumb 20 Mbit tbf (only ever deletes its own tbf) |
| `rx_bytes(client)` | reads `/sys/class/net/v-cN/statistics/rx_bytes` inside the client's namespace |
| `FlowReader` | a background thread per traffic process that parses its output as it arrives |
| `run_scenario()` | the main loop: once per second read the byte counters, collect new call and ping reports, start flows that are due, write the row, flush |
| `parse_decision_line()`, `read_decisions()` | read M5's `decisions.log` and keep the lines that fall inside the run |
| `adaptive_timing()` | `restore_s` and `lend_after_call_s` from those decisions |
| `summarize()` | report numbers from the rows (and the raw ping file) |
| `give_back_to_user()` | under sudo, hands the result files back to your normal user |

Throughput comes from the kernel's byte counters rather than iperf3, because they count every byte the client actually received, whatever program sent it. Mbit/s is `delta bytes × 8 / delta seconds / 10^6`, using the measured time between reads rather than assuming exactly one second. Whatever happens (an error or Ctrl+C), the `finally` block stops the flows, stops the servers and removes the baseline qdisc. A partial CSV is kept.

### graphs.py
For each CSV it writes `<name>_timeline.png` with three panels: throughput per client, ping RTT, and call jitter (line) plus loss (bars). Dashed grey lines mark every traffic event and are labelled on the top panel. If `<name>_decisions.csv` exists, solid lines mark M5's mode changes: green for `-> LENT`, red for `-> NORMAL`. Given two or more CSVs it also writes `comparison.png`, one bar chart per metric (bulk Mbit/s, loaded RTT average and p95, call jitter, call loss, and seconds to restore from the summary), and prints the same table in the terminal. The first CSV you pass is treated as "before".

## Testing and expected observations

Unit tests need no root and no lab:

```bash
python3 -m unittest discover -s tests -v
```

They cover input checks, the parsers (with lines copied from real iperf3 3.16 and ping output), scenario validation, phase logic and summary maths. The graph tests run when matplotlib is installed and are skipped otherwise.

Lab checks, in order:

| Check | How | What you should see |
|---|---|---|
| Connectivity | `sudo ./setup_ns.sh` | five `OK` lines |
| Offloads | `sudo ip netns exec gw ethtool -k v-lan-gw \| grep offload` | tcp-segmentation, generic-segmentation and generic-receive all `off` |
| iperf3 works | `sudo python3 traffic.py servers start` then `bulk c1 3` | several Gbit/s: veth with no limit is very fast, which is why the baseline needs tbf |
| Fake call | `sudo python3 traffic.py call c2 3` | about 2 Mbit/s, near-zero jitter, 0% loss |
| Baseline congestion | `sudo ./run_scenario.py baseline` | c1 near 20 Mbit/s; ping RTT climbs from about 0.1 ms to several hundred ms once the download starts (bufferbloat) |
| CSV correct | open the CSV | one row per second, `total_mbps` ≤ about 20 in baseline, events at 5, 15, 45, 55, 60 |
| Graphs | `python3 graphs.py ../results/baseline.csv` | a PNG with three panels and event lines |
| Cleanup | `sudo ./teardown.sh` then `ip netns list` | empty |

Measured in the development run (`docs/sample_run`): baseline loaded RTT averaged 334 ms (p95 411 ms) against 0.13 ms idle. The call lost very little (0.4% on average, with short bursts up to about 7% when it started), because the tbf queue holds up to 400 ms of packets: under this baseline the call mostly suffers **delay** rather than loss. Report what your own runs show.

## Known limitations

- iperf3's jitter is the variation in packet spacing. A queue that is constantly full adds a large but steady delay, so jitter can look small while RTT is huge. That is why ping RTT is recorded too.
- Per-second values are aligned to the runner's clock, while iperf3's 1 s intervals start when its connection opens, so a value can land one row late. Averages are unaffected.
- Only one fake call can run at a time (one server on 5202). `validate_scenario` enforces this.
- In managed mode, ping packets match no rule in `policy.yaml` (rules are TCP 5201 and UDP 5202), so M4 gives them mark 0 and they travel in the **default** class `1:f0`, not in the realtime class with the call. Ping RTT therefore shows the delay of the default queue, a stand-in for the call's delay, not the call's own delay. The call's own quality is in `call_jitter_ms` and `call_loss_pct`.
- Pinging every 0.2 s is the fastest rate ping allows for normal users. Running as root would allow faster probes, but 5 per second is enough for these averages.
