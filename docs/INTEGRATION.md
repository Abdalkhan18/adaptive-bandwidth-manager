# Integrating M5 with M2, M3 and M4

M5 doesn't change anyone else's code. It only calls the functions listed in Team Guide 4.4.

## 1. Put the files in the repo

Copy into the root of `bwmanager/`:

```
main.py  shared_state.py  policy.yaml
controller/__init__.py  controller/adaptive.py  controller/decision_log.py
mocks/   tests/   docs/
```

Every package folder (`policy/`, `enforcer/`, `classify/`, `monitor/`, `dashboard/`, `controller/`) needs an `__init__.py` (it can be empty), otherwise Python can't import from it.

## 2. Where main.py looks for each function

`load_backends()` in `main.py` is the only place that knows module names:

| Function | Searched in |
|---|---|
| `load_policy`, `watch_policy` | `policy.loader`, `policy.watcher` |
| `apply_policy`, `update_class`, `cleanup` (M3) | `enforcer.tc` |
| `apply_rules`, `get_usage`, `get_class_usage`, `cleanup` (M4) | `classify.nft`, `monitor.usage`, `classify.monitor.usage` |
| Flask `app` object | `dashboard.app` |

It takes each function from the first module that has it, so it doesn't matter whether M4 put `get_class_usage` in `nft.py` or `usage.py`. If a teammate used different file names, change the lists in `load_backends()` and nothing else. If a function is missing, `main.py` stops with a message saying which one and where it looked.

## 3. What each teammate must make sure of

**M2**
- `load_policy(path)` fills `normal_max_mbps` when it's missing.
- `watch_policy(path, on_change)` may block forever; M5 runs it in its own thread. It should call `on_change` only for valid files and set `shared_state.update(policy_error="...")` for invalid ones. M5 clears `policy_error` after a successful apply.
- `dashboard/app.py` exposes a Flask object called `app` and reads `shared_state.snapshot()`. M5 runs it with `use_reloader=False` on `0.0.0.0:5000`.

**M3**
- `apply_policy(policy)` starts bulk at `normal_max_mbps`. M5 relies on this: after a reload it sets its own mode to NORMAL without calling `update_class`.
- `update_class(name, min_mbps, max_mbps)` raises an exception when tc fails. M5 catches it, logs it, and retries on the next cycle.

**M4**
- `get_class_usage()` returns Mbps as numbers, with keys `realtime` and `bulk`. The first call after `apply_rules` returns 0; M5 ignores that first sample.

### Checked against M4's real code (classify/nft.py, monitor/usage.py, 25 Nov)

- **Folder layout must be fixed by M4.** `nft.py` says `from classify.monitor import usage`, but `monitor.zip` puts `monitor/` at the top level of the repo. As delivered, `import classify.nft` fails. One of these two must change (M4's choice):
  - move it to `classify/monitor/usage.py`, or
  - change the line in `nft.py` to `from monitor import usage`.

  `main.py` finds M4 either way. If the import is broken it prints `classify.nft exists but could not be imported: No module named 'classify.monitor'`.
- **M4 returns False instead of raising.** `apply_rules()` and `cleanup()` print a message and return `False` when nft fails. `main.py` now checks for `False` (function `_check`), so a failed `apply_rules` stops start-up, rolls back a reload, and shows up as `failed` in the log. If M3 does the same, it's handled too.
- **Read errors return `{}`.** When `nft -j list` fails, `get_class_usage()` returns `{}`. The controller logs a warning and skips that cycle without counting it as idle.
- **Averaging.** `usage.py` averages the last two readings, so after a call ends the realtime value is about half for one more cycle. In practice lending happens 4 cycles (about 8 s) after the call stops, not 3. Calls *starting* are still noticed in the first cycle.
- `tests/test_with_real_m4.py` runs the controller on M4's real code with a fake `nft` command and a fake clock. With M4 placed as `classify/monitor/usage.py` all 5 tests passed. Without M4 in the repo they're skipped.

## 4. Order of checks in the lab

1. `python3 -m unittest discover -s tests -t . -v` passes (no root).
2. `python3 main.py --mock --no-dashboard` shows NORMAL -> LENT -> NORMAL lines.
3. `python3 main.py --mock` with M2's dashboard present: open `http://localhost:5000`, the badge flips between NORMAL and LENT.
4. In the lab: `sudo ./testbed/setup_ns.sh`, then from the **repo root** `sudo ip netns exec gw ./venv/bin/python main.py`. Run it from the repo root so `decisions.log` lands where M1's `run_scenario.py` looks for it.
5. Start downloads on c1 and c3 with M1's tools: `sudo python3 testbed/traffic.py servers start`, then `sudo python3 testbed/traffic.py bulk c1 120` and the same for c3 in a second terminal. After 3 cycles (about 6 s) the log says `NORMAL -> LENT` and `sudo ip netns exec gw tc class show dev v-lan-gw` shows `1:20` with `ceil 20Mbit`. Use two clients: each client is capped at its own 10 Mbit/s limit, so one download alone never shows the 12/20 difference.
6. Start the fake call: `sudo python3 testbed/traffic.py call c2 30`. Within one or two cycles the log says `LENT -> NORMAL` and `1:20` is back to `ceil 12Mbit`.
6b. For the measured version of steps 5 and 6, run M1's `sudo ./testbed/run_scenario.py adaptive`. It reads `decisions.log` and writes `restore_s` and `lend_after_call_s` into its summary.
7. Edit `policy.yaml` (e.g. `normal_max_mbps: 10`). The log shows `policy reloaded: mode reset to NORMAL`.
8. Ctrl+C. Check `tc qdisc show dev v-lan-gw` shows no htb root and `nft list ruleset` has no `shaper` table.

Steps 4 to 8 haven't been run yet, since the other modules don't exist in this folder. Write down what actually happens when you run them.

## 5. Agreement with M1 (test bed)

| Item | M1 uses | Policy / M4 / M5 use |
|---|---|---|
| Clients | c1 10.0.0.2, c2 10.0.0.3, c3 10.0.0.4 | clients 1, 2, 3 in `policy.yaml`, same order |
| Shaped interface | `v-lan-gw` in `gw` | `interface: v-lan-gw` |
| Bulk download | TCP, server port 5201, `-R` | rule `{class: bulk, proto: tcp, port: 5201}`, M4 matches `tcp sport 5201` |
| Fake call | UDP 2 Mbit/s, server port 5202, `-R` | rule `{class: realtime, proto: udp, port: 5202}`; 2 Mbit/s is well above `active_threshold_mbps` 0.2 |
| Ping probe | ICMP | matches no rule, goes to the default class `1:f0` |
| Dashboard | management link 172.16.0.2 | Flask on `0.0.0.0:5000` |
| Manager stop | `teardown.sh` sends SIGTERM to processes in `gw` | `main.py` treats SIGTERM like Ctrl+C and runs both cleanups |
| Decision times | `run_scenario.py` reads `<repo>/decisions.log` | `DecisionLog` writes `YYYY-MM-DD HH:MM:SS.mmm  OLD -> NEW  msg` |
| S5 policies | `testbed/policies/s5_*.yaml` | `main.py --policy ...`; 12/12 and 20/20 switch lending off |

If you change the format of a `decisions.log` line, run M1's tests (`TestM5Decisions`) too.

## 6. Common problems

| Symptom | Likely cause |
|---|---|
| `Cannot find a teammate's module` | running from the wrong folder, or a missing `__init__.py` |
| Never goes to LENT | realtime usage never below 0.2 (check M4 marks), or `normal_max_mbps == max_mbps` |
| Goes to LENT during a call | M4 counting the call in the wrong class (sport/dport direction) |
| `could not lend bandwidth` errors | `update_class` builds a bad tc command; run it by hand |
| Dashboard empty | Flask not installed, or the dashboard imports a different `shared_state` (run from repo root) |
