# About these files

These are real outputs of `run_scenario.py`, recorded on 2026-11-25 while the code was being written. They are here so you can see the CSV format and check the graphs. Read the caveats before you quote any number.

- The lab ran inside an unprivileged user namespace (`unshare -Urnm`) on an Ubuntu 24.04 laptop, not under `sudo`. Namespaces, veth links, the bridge, tc and iperf3 behave the same; only the way the lab is entered differs.
- `managed.*` was **not** measured against the team's bandwidth manager. M3/M4/M5 did not exist yet, so a static HTB tree and nft marks copied from the Team Guide's M3 manual script stood in for them (bulk ceil 12 Mbit, per-client ceil 10 Mbit, call in the realtime class). It shows that the measurement path works in managed mode. It is not a result for the project.
- `baseline.*` is a genuine S1 run with the guide's tbf 20 Mbit qdisc.

For the report, rerun both scenarios on your own lab with the real manager and use those files.
