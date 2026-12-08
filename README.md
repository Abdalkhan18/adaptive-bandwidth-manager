# Adaptive Bandwidth Manager

CN Lab project · 5 members · Linux `tc` + nftables + Python

On a shared link, one big download can eat all the bandwidth and make video calls stutter. This is a traffic manager for a Linux gateway:

1. An admin writes rules in `policy.yaml` (calls first, downloads get the rest, each student max 10 Mbps).
2. The program **measures** who is using how much (nftables counters).
3. It tells Linux `tc` how to **share** the link (HTB + fq_codel).
4. Every 2 s it **adapts**: spare bandwidth is lent to downloads and taken back when a call starts.
5. A web dashboard shows all of this live.

## ▶ Presenting it

- **Live demo console** (on the Ubuntu lab laptop): `sudo ./start_demo.sh`, then open **http://localhost:8080**. One page drives the whole demo: a step-by-step walkthrough with buttons, live charts, and a tab for each module.
- **Online simulation** (any computer, nothing to install): **https://abdalkhan18.github.io/adaptive-bandwidth-manager/**. The same console, running a labelled model of the system; its Results tab shows real recorded runs.
- **Team study guide (PDF):** [docs/Adaptive_Bandwidth_Manager_Team_Study_Guide.pdf](docs/Adaptive_Bandwidth_Manager_Team_Study_Guide.pdf) explains every module and its code step by step, the website, and how to present.
- **The full walkthrough:** [PRESENTING.md](PRESENTING.md) has the setup, the 8-minute run sheet (who clicks what, what to say), the numbers to quote, the backup plan, and likely questions.

## Results (recorded with the real code, [details](docs/recorded_run/README.md))

| | Without manager (S1) | With manager (S2) |
|---|---|---|
| Ping delay during a download | 11.5 ms | **0.06 ms** |
| Call jitter | 0.97 ms | **0.03 ms** |
| c1 download | 18.8 Mbit/s (takes everything) | 9.97 Mbit/s (its 10 Mbit limit) |

S3: three downloads split 6.63 / 6.64 / 6.63 Mbit/s. S6: a policy edit is live in tc 0.2–1.0 s after saving. M4's usage figures are within 3.5 % of iperf3's. S4: bandwidth is taken back **1.1 s** after a call starts and lent again ~9 s after it ends. S5 (static 12 / static 20 / adaptive): bulk 12.0 / 19.1 / 16.4 Mbit/s, with the call clean in all three.

## Architecture

```
policy.yaml
   | M2 loads, validates, hot-reloads
   v
policy dict ----------+------------------+------------------+
                      v                  v                  v
              M3 tc enforcer     M4 classifier       M5 controller
              (HTB + fq_codel)   (nft packet marks)  (every 2 s)
                      ^                  |                  |
                      |          M4 usage monitor --> shared_state --> M2 dashboard + CLI
                      +----------- update_class() <---------+

M1: test bed (namespaces), traffic generators, scenario runner, graphs.
```

Packet path: server -> gateway -> nftables marks the packet `0xcnn` (class *c*, client *nn*) -> leaves through `v-lan-gw` -> a tc `fw` filter puts it in leaf `1:cnn` -> HTB shapes it, fq_codel keeps the leaf's queue short.

## Who did what

| # | Module | Code | Docs |
|---|---|---|---|
| M1 | Test bed and evaluation | `testbed/` | [README](docs/README_M1.md) · [report](docs/M1_report_chapter.md) · [demo](docs/M1_presentation.md) |
| M2 | Policy engine and dashboard | `policy/`, `dashboard/` | [README](docs/README_M2.md) · [report](docs/report_ch_m2_policy.md) |
| M3 | tc enforcer | `enforcer/` | [README](docs/README_M3.md) · [report](docs/report_ch_m3_enforcer.md) · [demo](docs/M3_presentation.md) |
| M4 | Classifier and usage monitor | `classify/nft.py`, `classify/monitor/usage.py` | [README](docs/README_M4.md) · [report](docs/report_ch_m4_classifier.md) |
| M5 | Adaptive controller and integration | `main.py`, `shared_state.py`, `controller/` | [README](docs/README_M5.md) · [integration](docs/INTEGRATION.md) · [report](docs/report_ch_m5_controller.md) · [intro chapter](docs/report_ch1_introduction_architecture.md) · [demo](docs/presentation_script.md) |
| all | Demo console | `presenter/`, `start_demo.sh` | [PRESENTING.md](PRESENTING.md) |

## Repo layout

```
bwmanager/
  policy.yaml  main.py  shared_state.py                       (M5)
  policy/      loader.py validator.py watcher.py              (M2)
  dashboard/   app.py cli.py templates/                       (M2)
  enforcer/    tc.py manual_tree.sh                           (M3)
  classify/    nft.py  monitor/usage.py                       (M4)
  controller/  adaptive.py decision_log.py                    (M5)
  mocks/       fake M2/M3/M4 for running M5 without root      (M5)
  testbed/     setup_ns.sh teardown.sh traffic.py run_scenario.py graphs.py policies/   (M1)
  presenter/   app.py (demo console backend) + static/ (the page, works offline)
  start_demo.sh  one command: install, build the lab, start the console
  tests/       one test file per module, all run together
  docs/        READMEs, report chapters, presentation scripts, recorded_run/
```

## Setup (Ubuntu 24.04 or an Ubuntu VM; WSL2 often lacks the tc modules)

```bash
sudo apt install -y iproute2 nftables iperf3 ethtool python3-venv
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
```

## Run

```bash
sudo ./start_demo.sh                                         # easiest: everything + the console on :8080
```

Or step by step:

```bash
./venv/bin/python -m unittest discover -s tests -t .        # all 154 tests, no root needed
sudo ./testbed/setup_ns.sh                                   # build the lab (M1)
sudo ip netns exec gw ./venv/bin/python main.py              # run the manager, from the repo root
# dashboard: http://172.16.0.2:5000 from the host browser
sudo ./testbed/run_scenario.py adaptive                      # measured scenario, in another terminal
sudo ./testbed/teardown.sh                                   # remove the lab
```

Without root or a lab, `python3 main.py --mock` runs the controller and dashboard on simulated traffic.

## Demo (about 8 minutes, Team Guide section 8)

1. **M1:** show the lab and run the baseline. The call stutters.
2. **M2:** show the YAML and the dashboard.
3. **M3:** show the tree with `tc -s class show dev v-lan-gw`.
4. **M4:** show the marks and counters (`nft list ruleset`).
5. **M5:** turn the manager on. The call is smooth. Stop the call: bulk is lent more. Start it again: bulk is restored.
6. **M2:** edit the YAML live (hot reload).
7. **M1:** show the before/after graph and sum up.

## Cheat sheet (inside the gateway)

```bash
sudo ip netns exec gw tc -s class show dev v-lan-gw     # queues and byte counts
sudo ip netns exec gw python3 -m enforcer.tc stats       # the same as a table
sudo ip netns exec gw tc qdisc show dev v-lan-gw
sudo ip netns exec gw nft list ruleset                   # marks and counters
sudo ip netns exec gw tc qdisc del dev v-lan-gw root     # wipe tc
sudo ip netns exec gw nft delete table ip shaper         # wipe nft
```

## Integration notes

How the five modules were combined, without changing anyone's code:

- **M4's folder.** `nft.py` imports `from classify.monitor import usage`, so `usage.py` sits in `classify/monitor/`, which also matches the guide's layout. With that, `main.py` finds M4, and M5's five tests against M4's real code run (they were skipped before).
- **Package files.** `enforcer/`, `classify/` and `classify/monitor/` got empty `__init__.py` files so Python can import them.
- **Numbering check.** `tests/test_tc.py` checks that M3's tc filter marks are exactly the marks M2's validator and M4's `nft.py` compute (`0x101` ... `0x203`).
- **Whole suite.** 154 tests pass together: M1 25, M2 31, M3 31, M4 18, M5 39 (including M5 driving M4's real code), and the demo console 10. Two of them use the real kernel when run as root (M3 builds the real tc tree; M4 loads its real nftables ruleset).
- **Run end to end for real.** The full system ran in a namespace lab with real iperf3 traffic: M1's runner recorded every scenario (`docs/recorded_run/`), and the console was driven through the whole demo in a browser. That kernel lacked the `fq_codel` and `fw` tc modules, so M3 fell back automatically (see [README_M3](docs/README_M3.md)). On Ubuntu 24.04 the real modules are used.
- **Known limits** (for the report): per-client limits apply per class; only downloads are shaped; with 10 or more classes M4 writes the class digit of a mark in decimal while M2/M3 use hex (fine for our 2 classes).
- **Still to do on the presentation laptop:** re-run the scenarios there (Results tab or `run_scenario.py`) so the report uses that machine's numbers, put the S5 sentence into M5's script ("adaptive got 16.4 of static-20's 19.1 Mbit/s while keeping 8 Mbit of headroom during calls"), and record a backup video.
