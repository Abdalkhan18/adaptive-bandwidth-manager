# Chapter: Experimental Setup and Results

> Fill every `[ ]` from your own final runs (`results/*_summary.json` and the PNGs). The numbers quoted in 4.1 come from the development run in `docs/sample_run` and are labelled that way. Replace or keep them, but don't mix them with final results without saying which is which.

## 1. Goal of the evaluation

We wanted to answer two questions with measurements rather than opinion:

1. On a plain shared link with no traffic management, does one large download really hurt a real-time call?
2. With the Adaptive Bandwidth Manager running, does the call recover, and does the download still get the bandwidth the call isn't using?

To answer them we needed a lab that anyone on the team could rebuild from scratch in seconds and get the same behaviour every time, plus a measurement tool that records what happened second by second.

## 2. Test bed

### 2.1 Topology

The lab runs on one Ubuntu 24.04 machine using Linux network namespaces. Each namespace has its own interfaces, addresses and routes, so it behaves like a separate computer. Virtual Ethernet (veth) pairs act as cables between them.

```
 c1 10.0.0.2 --\
 c2 10.0.0.3 ---- sw (bridge) ---- gw ---------------- srv
 c3 10.0.0.4 --/              10.0.0.1 | 192.168.100.1   192.168.100.2
                              (v-lan-gw)
```

| Namespace | Role |
|---|---|
| `srv` | the "internet": iperf3 servers that send downloads and the fake call |
| `gw` | the gateway router; the bandwidth manager runs here |
| `sw` | a switch (Linux bridge) joining the gateway and the clients |
| `c1`, `c2`, `c3` | three users on the LAN |

All download traffic leaves the gateway through `v-lan-gw`. Linux tc can only shape outgoing traffic, so this interface is where both the baseline limit and the manager's HTB tree are applied.

### 2.2 Making the measurements trustworthy

- **Offloads off.** TSO, GSO and GRO are disabled on every veth. With them on, the kernel moves packets of up to 64 KB, and the shaper and counters see a few huge packets instead of many normal ones.
- **An artificial bottleneck.** veth links are not limited by hardware. We measured about 4 Gbit/s on ours, so nothing would ever congest. The baseline therefore adds a single 20 Mbit/s token bucket (`tbf rate 20mbit burst 32kb latency 400ms`) with one queue and no priorities. This plays the part of an ordinary home router.
- **Separate servers per flow.** An iperf3 server handles one test at a time, so every concurrent flow has its own server (port 5201 on three addresses, 5202 for the call).
- **Clean start.** `setup_ns.sh` always tears down the previous lab first and finishes with a ping check from every client.
- **No IPv6.** Disabled inside the lab so background IPv6 packets don't appear in the byte counts.

### 2.3 Traffic

| Traffic | Tool | Models |
|---|---|---|
| Bulk download | iperf3 TCP, server → client, port 5201 | a large file download |
| Fake call | iperf3 UDP at 2 Mbit/s, server → client, port 5202 | a video call |
| Probe | ping every 0.2 s from the call's client | what the call user feels as delay |

### 2.4 What we measure and how

`run_scenario.py` writes one CSV row per second:

- **Throughput per client**: from each client interface's kernel receive counter (`rx_bytes`), `Δbytes × 8 / Δt`. It counts every byte the client actually received.
- **Call jitter and loss**: from the fake call's own per-second iperf3 report. iperf3 numbers every UDP packet, so the receiver knows exactly how many went missing.
- **RTT**: from ping. Every reply is also saved separately with a phase (`idle`, `loaded`, or `drain` for 3 s after a download ends) so we can compute exact averages and the 95th percentile.
- **Events**: when each flow starts and stops, drawn as dashed lines on the graphs.

### 2.5 Scenarios

| # | Scenario | Timeline | Measures |
|---|---|---|---|
| S1 | Baseline: dumb 20 Mbit link | ping 1-60 s, download c1 5-55 s, call c2 15-45 s | RTT, jitter, loss |
| S2 | Manager on, same traffic | same | same |
| S3 | Three clients download at once | c1, c2, c3 at 3-36 s | Mbit/s per client |
| S4 | Adaptive: call off, on, off | downloads on c1 and c3 2-88 s, call c2 30-60 s | bulk Mbit/s over time, M5 mode changes |
| S5 | Static ceil 12 vs static ceil 20 vs adaptive | S4 timeline, three policies (`testbed/policies/`) | bulk Mbit/s when idle, RTT at call start, seconds to restore |

S4 uses two downloading clients because each client's leaf class is capped at its own limit (10 Mbit/s). One download could never go past 10, so it couldn't show the bulk class ceiling moving between 12 and 20.

For managed runs, the runner also reads the controller's `decisions.log` (written by M5) and records every NORMAL/LENT change on the same clock as the measurements. That gives the exact time from call start to the bulk ceiling being restored.
| S6 | Edit the YAML while running | any | time to take effect |
| S7 | Save an invalid YAML | any | old policy keeps running |

## 3. Procedure

```bash
sudo ./setup_ns.sh
sudo ./run_scenario.py baseline
# start the manager in gw (M5 main.py), then:
sudo ./run_scenario.py managed
python3 graphs.py ../results/baseline.csv ../results/managed.csv
```

Each scenario was run [ ] times. We report [the median run / the mean of runs]. Between runs the lab was [rebuilt / left as is].

## 4. Results

### 4.1 S1: the problem (baseline)

Figure [ ]: `baseline_timeline.png`.

Development run (`docs/sample_run/baseline_summary.json`):

| Metric | Idle | During download |
|---|---|---|
| Ping RTT, average | 0.13 ms | 333.6 ms |
| Ping RTT, 95th percentile | – | 411 ms |
| Download throughput (c1) | – | 18.7 Mbit/s average |
| Call jitter, average | – | 0.57 ms |
| Call loss, average | – | 0.40 % (short bursts up to about 7 %) |

As soon as the download starts, RTT climbs over about 8 seconds from a fraction of a millisecond to around 350 ms and stays there. This is bufferbloat: TCP fills the single 400 ms queue, and every call packet has to wait behind it. A delay of about 350 ms each way is well beyond what is comfortable for a conversation.

Loss was lower than we expected. The big queue holds packets instead of dropping them, so in this baseline the call mainly suffers **delay**, with loss appearing as short bursts. iperf3's jitter stays small because a constantly full queue adds a steady delay, and jitter measures change in delay. This is why we record RTT alongside jitter and loss.

Final run: [ ]

### 4.2 S2: with the manager

Figure [ ]: `managed_timeline.png` and `comparison.png`.

| Metric | Baseline (S1) | Managed (S2) |
|---|---|---|
| Loaded RTT, average (ms) | [ ] | [ ] |
| Loaded RTT, p95 (ms) | [ ] | [ ] |
| Call jitter, average (ms) | [ ] | [ ] |
| Call loss, average (%) | [ ] | [ ] |
| Download average (Mbit/s) | [ ] | [ ] |

[Describe: did RTT stay near idle? The download is capped at the per-client limit (10 Mbit/s in our policy), so expect a lower download figure. Say whether you think that trade is acceptable.]

### 4.3 S3: fairness

| Client | Average Mbit/s | Limit |
|---|---|---|
| c1 | [ ] | 10 |
| c2 | [ ] | 10 |
| c3 | [ ] | 10 |

[Each client should be at or below its limit. There is no call in S3, so with the adaptive policy M5 lends after about 6 s: expect about 4 Mbit/s each (bulk at 12) at first, then about 6.7 each (bulk at 20). `three_clients_decisions.csv` shows when the change happened. Note the per-class limitation from the Team Guide: a client's limit applies inside each class, not across classes.]

### 4.4 S4 and S5: adaptive lending

Figure [ ]: `adaptive_adaptive_timeline.png`. c1 and c3 throughput over time, grey lines for traffic events, green/red lines for M5's mode changes.

| Setup (policy file) | Bulk Mbit/s c1+c3, call idle | Bulk Mbit/s c1+c3, call active | RTT in first 5 s of the call (ms) | Seconds to restore | Seconds to lend after call |
|---|---|---|---|---|---|
| Static ceil 12 (`s5_static12.yaml`) | [ ] | [ ] | [ ] | – | – |
| Static ceil 20 (`s5_static20.yaml`) | [ ] | [ ] | [ ] | – | – |
| Adaptive (`s5_adaptive.yaml`) | [ ] | [ ] | [ ] | [ ] | [ ] |

"Seconds to restore" and "seconds to lend after call" are `restore_s` and `lend_after_call_s` in `adaptive_adaptive_summary.json`. They're computed from M5's millisecond timestamps, not read off the graph. M5's design predicts restore within one or two 2-second cycles, and lending again about 8 s after the call ends. [Compare with what you measured. If adaptive does not beat static ceil 20, say so. The Team Guide treats that as a valid finding.]

### 4.5 S6 and S7

| Test | Result |
|---|---|
| S6: time from saving the YAML to the change showing in the CSV | [ ] s |
| S7: invalid YAML, did the old policy keep running? | [yes/no, screenshot] |

## 5. Threats to validity

- Everything runs on one machine. The veth links and the CPU are shared, so very high rates would be limited by the CPU rather than the network. At 20 Mbit/s this is not an issue: unshaped veth reached about 4 Gbit/s.
- Per-second rows follow the runner's clock while iperf3 reports follow the connection's clock, so a value can appear one row late. Averages are unaffected.
- ping measures the round trip on the call client's path, not the call packets themselves. It is a stand-in for the delay the call experiences. With the manager on, ping packets match no policy rule, so they go through the default class rather than the realtime class. Managed-mode RTT is the default queue's delay, and the call's own quality is shown by its jitter and loss.
- The baseline is one specific "dumb router" (a 400 ms tbf queue). A router with a smaller buffer would show less delay and more loss.
- [Number of repetitions, and how much runs differed from each other.]

## 6. Summary of findings

[Three or four sentences in your own words, quoting the main numbers from 4.1-4.4.]
