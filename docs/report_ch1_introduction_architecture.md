# Chapter 1. Introduction

## 1.1 The problem

Several people share one internet link. One of them starts a large download. TCP keeps speeding up until the link is full and the router's queue is long, and every other packet now waits behind the download's packets. A video call on the same link gets high delay, jitter and lost packets, so it freezes or stutters, even though it only needs about 2 Mbit/s out of 20.

The link isn't too small. The problem is that nothing on the gateway decides who goes first.

## 1.2 What we built

The Adaptive Bandwidth Manager runs on a Linux gateway and does four things:

1. An administrator writes the rules in a YAML file: calls first, downloads get the rest, each student at most 10 Mbit/s.
2. Linux traffic control (`tc`) with HTB and fq_codel enforces those rules.
3. nftables marks every packet with its class and client, and counts the bytes.
4. A controller checks the counters every 2 seconds. When no call is running it lends the spare bandwidth to downloads, and it takes it back as soon as a call starts.

A web dashboard shows all of this live, and editing the YAML file changes the behaviour within about a second without a restart.

## 1.3 Goals

- A call stays smooth while a large download runs on the same link.
- Downloads together use the whole link when nobody is calling (each client still within its own limit).
- Each client is held to its own limit.
- Bad configuration never crashes the system; the old policy keeps running.
- Stopping the program leaves the gateway as it was before.

## 1.4 Scope and honest limits

- We shape only the gateway's outgoing direction on the LAN side (downloads), because `tc` shapes egress traffic and downloads are the problem we're solving.
- A client's limit applies inside each class separately, not as one total across classes.
- HTB already lets bulk borrow unused realtime bandwidth by itself. The controller is useful because it lets the administrator hold bulk below the full link in normal times, so a call that starts has headroom straight away. Whether that helps measurably is tested in scenario S5, and we report what we measured.
- Everything was built and tested in Linux network namespaces on one machine, not on real hardware.

# Chapter 2. System architecture

## 2.1 The modules

| Module | Job | Main functions |
|---|---|---|
| M1 Test bed | Network namespaces, traffic generators, scenarios, graphs | `setup_ns.sh`, `run_scenario.py` |
| M2 Policy and dashboard | Load and validate YAML, watch for edits, Flask dashboard | `load_policy`, `watch_policy` |
| M3 tc enforcer | Build and change the HTB + fq_codel tree | `apply_policy`, `update_class`, `cleanup` |
| M4 Classifier and monitor | nftables marks and counters, Mbps per class and client | `apply_rules`, `get_usage`, `get_class_usage` |
| M5 Controller and integration | `main.py`, control loop, shared state, decision log | `AdaptiveController.step`, `shared_state.snapshot` |

## 2.2 How the parts connect

```
                       policy.yaml
                            |  M2 load_policy / watch_policy
                            v
                       policy dict
          +-----------------+------------------+
          v                 v                  v
   M3 apply_policy     M4 apply_rules     M5 controller (every 2 s)
   (HTB + fq_codel)    (nft marks)              |
          ^                 |                   |
          |                 v                   v
          |        M4 get_class_usage --> AdaptiveController.step
          |                                     |
          +------------ M3 update_class <-------+
                                                |
                                                v
                          shared_state  --->  M2 dashboard (Flask)
                                |
                                +-------->  decisions.log
```

## 2.3 The path of one packet

1. A server sends a packet to client 10.0.0.2.
2. It arrives at the gateway. In the nftables `forward` hook, M4's rule recognises it (for example TCP source port 5201) and sets the mark `0x201`: class 2 (bulk), client 01.
3. A second nftables chain counts its bytes per client and per mark.
4. The packet leaves through `v-lan-gw`. tc reads the mark, and the `fw` filter sends it to leaf class `1:201`.
5. HTB decides when the packet may go, based on that class's rate and ceiling. fq_codel inside the leaf keeps the queue short and fair between flows.

## 2.4 The tc tree

```
1:1  total link (20 Mbit)
 |- 1:10 realtime  (rate 6, ceil 20, prio 1)
 |     |- 1:101  client 1   fq_codel
 |     '- 1:102  client 2   fq_codel
 |- 1:20 bulk      (rate 2, ceil 12 normally / 20 when lending, prio 3)
 |     |- 1:201  client 1   fq_codel
 |     '- 1:202  client 2   fq_codel
 '- 1:f0 default  (rate 1, ceil 20, prio 4)  fq_codel
```

The controller changes one number in this tree: the ceiling of `1:20`.

## 2.5 Threads in the running program

| Thread | Started by | What it does |
|---|---|---|
| main | `python3 main.py` | Runs the control loop every `poll_seconds` |
| policy-watcher | `Manager.start_watcher` | M2 checks the YAML file every second |
| dashboard | `Manager.start_dashboard` | Flask serves `/` and `/api/state` |

They share data only through `shared_state` (protected by a lock) and through `Manager.lock`, which makes sure a policy reload never happens halfway through a control cycle.

## 2.6 Contracts between modules

The team agreed on fixed function names and data shapes on day one (Team Guide section 4). Because of that, each module could be built and tested alone against mocks, and joined in week 3. M5's `mocks/` folder holds the stand-ins it used.
