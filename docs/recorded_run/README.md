# Recorded run (28 Nov 2026)

Every Team Guide scenario, recorded by running the real code: M1's `run_scenario.py` and `graphs.py`, with M5's `main.py` driving M2, M3 and M4 inside the gateway namespace.

| Scenario | Key result |
|---|---|
| S1 baseline (M1's tbf 20 Mbit, no manager) | ping RTT under load **11.54 ms** avg (p95 13.6) vs 0.06 idle, about 190x worse; call jitter 0.97 ms; c1 takes 18.8 Mbit/s |
| S2 manager on, same traffic | ping RTT under load **0.06 ms**; call jitter **0.03 ms**, 0 % loss; c1 capped at its 10 Mbit/s limit (9.97) |
| S3 three clients | 6.63 / 6.64 / 6.63 Mbit/s: an even split of 20 |
| S4 adaptive | lent with no call (both downloads ~10); call starts -> restored in **1.1 s**; lent again 9.1 s after the call ends |
| S5 static 12 / static 20 / adaptive | bulk 11.97 / 19.13 / 16.36 Mbit/s; call jitter 0.06 / 0.06 / 0.04 ms, 0 % loss in all three |

**Honest S5 finding:** HTB already guarantees the realtime class its 6 Mbit/s, so the call was protected even with a static ceiling of 20. The adaptive controller gets most of static-20's throughput (16.4 vs 19.1 here, where the call was on for a third of the run), while keeping 8 Mbit/s of headroom whenever a call is active, which static 20 does not. That is exactly the trade-off the Team Guide asks us to report.

**Differences from the lab VM.** This kernel had no `fq_codel` or `fw` tc modules, so M3 used its automatic fallback: pfifo leaves, and nft copying the mark into the packet priority, which HTB reads directly. S1 used M1's real `tbf` baseline, unchanged. On Ubuntu 24.04 the real modules are used, so re-run on the VM for the final report.

Files: `<scenario>.csv` (one row per second), `_ping.csv`, `_decisions.csv`, `_summary.json`, and the graphs (`*.png`).
