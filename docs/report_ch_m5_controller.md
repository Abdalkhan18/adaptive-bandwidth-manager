# Chapter: The adaptive controller (M5)

## 1. The idea in one paragraph

The bulk class (downloads) has two possible ceilings. In **NORMAL** mode it's held at `normal_max_mbps` (12 Mbit/s), which leaves 8 Mbit/s of free room for a call that could start at any time. When the controller has seen no call for a few cycles in a row, it switches to **LENT** mode and raises the ceiling to `max_mbps` (20 Mbit/s), so downloads may use the whole link. Each client is still held to its own `limit_mbps` (10), so it takes at least two downloading clients to fill 20. The moment a call shows up, it drops the ceiling back to 12 in the same cycle.

## 2. Settings it uses

| Name | Example | Meaning |
|---|---|---|
| `poll_seconds` | 2 | Time between two control cycles |
| `active_threshold_mbps` | 0.2 | Realtime traffic above this means "a call is running" |
| `idle_cycles_before_lend` | 3 | Quiet cycles in a row needed before lending |
| `bulk.min_mbps` | 2 | Bulk's guaranteed rate, never changed by the controller |
| `bulk.normal_max_mbps` | 12 | Bulk ceiling in NORMAL |
| `bulk.max_mbps` | 20 | Bulk ceiling in LENT |

Why 0.2 Mbit/s and not 0? An idle link still carries a little realtime-class noise (a stray packet, a keep-alive). A real call uses 1 to 3 Mbit/s, so 0.2 separates the two with a wide margin.

## 3. The variables inside the controller

| Variable | Meaning |
|---|---|
| `mode` | `"NORMAL"` or `"LENT"` |
| `idle_count` | How many quiet cycles in a row we've seen. Goes back to 0 on any active cycle |
| `waiting_for_first_sample` | True right after start or reload. The first measurement is thrown away |
| `enabled` | False if there's nothing to lend (`max_mbps <= normal_max_mbps`) or a class is missing |
| `last_realtime_mbps` | The last realtime reading, kept for debugging |

## 4. The algorithm, step by step

Every `poll_seconds`, `main.py` calls `controller.step(usage)` with M4's numbers, e.g. `{'realtime': 2.0, 'bulk': 11.6, 'default': 0.0}`.

1. **Check the number.** If `realtime` is missing, not a number, negative or NaN, the cycle is skipped and a warning is logged. Guessing could lend bandwidth in the middle of a call, so we don't.
2. **Drop the first sample.** M4 needs two counter readings to work out a speed, so its first answer is always 0. If we counted that 0 as idle, we'd lend one cycle early. The first sample after a start or a reload is ignored.
3. **Is a call active?** `active = realtime > active_threshold_mbps`. Exactly 0.2 counts as idle.
4. **Count.** Active: `idle_count = 0`. Idle: `idle_count += 1`.
5. **NORMAL to LENT.** If `mode == NORMAL` and `idle_count >= idle_cycles_before_lend`: call `update_class('bulk', 2, 20)`. Only if that works, set `mode = LENT` and log it.
6. **LENT to NORMAL.** If `mode == LENT` and `active`: call `update_class('bulk', 2, 12)`. Only if that works, set `mode = NORMAL` and log it.
7. **Otherwise do nothing.** No tc command is run when the mode stays the same, so tc is touched only on a real change.
8. `main.py` publishes the new state to `shared_state` for the dashboard.

## 5. State diagram

```
              active, or idle_count < 3           idle (quiet) cycle
                  +-------+                           +-------+
                  |       v                           |       v
              +-------------+   idle_count >= 3   +-------------+
  start  ---> |   NORMAL    | ------------------> |    LENT     |
  reload ---> |  bulk = 12  |  update_class(20)   |  bulk = 20  |
              +-------------+ <------------------ +-------------+
                                realtime active
                                update_class(12)
                                (same cycle)
```

In words:

- NORMAL stays NORMAL while a call runs, and while the idle streak is still shorter than 3.
- NORMAL goes to LENT on the 3rd quiet cycle in a row.
- LENT stays LENT while it's quiet.
- LENT goes to NORMAL on the first active cycle, without waiting.
- Start-up and every policy reload put the controller in NORMAL.

The same diagram in Mermaid (renders on GitHub):

```mermaid
stateDiagram-v2
    [*] --> NORMAL : start / policy reload
    NORMAL --> NORMAL : active, or idle_count < idle_cycles_before_lend
    NORMAL --> LENT : idle_count >= idle_cycles_before_lend\nupdate_class(bulk, min, max_mbps)
    LENT --> LENT : idle
    LENT --> NORMAL : realtime > threshold\nupdate_class(bulk, min, normal_max_mbps)
```

## 6. Why it doesn't flap

"Flapping" means switching back and forth every cycle, which would rebuild tc classes constantly and make the download's speed jump around. Three things prevent it:

- **Slow to lend, fast to restore.** Lending needs 3 quiet cycles (6 s). A call can pause for a second without bandwidth being lent. Restoring needs one active cycle, because a call is the thing we protect.
- **Any activity resets the count.** idle, idle, *active*, idle, idle doesn't lend: the count starts again from zero.
- **No action without a change.** `update_class` is called only on a transition, never twice for the same mode.

## 7. Worked example: a video call starts and stops

Settings: poll 2 s, threshold 0.2, 3 idle cycles, bulk 12 / 20. Clients 1 and 3 download the whole time (as in M1's `adaptive` scenario), and client 2 makes the call.

| Time | realtime (Mbps) | active? | idle_count | mode after | bulk ceiling | What happened |
|---|---|---|---|---|---|---|
| 0 s | 0.0 | - | 0 | NORMAL | 12 | first sample, ignored |
| 2 s | 0.0 | no | 1 | NORMAL | 12 | |
| 4 s | 0.0 | no | 2 | NORMAL | 12 | |
| 6 s | 0.0 | no | 3 | **LENT** | **20** | the two downloads go from about 6 to about 10 Mbit/s each |
| 8 s | 0.0 | no | 4 | LENT | 20 | no tc command |
| 9 s | | | | | | *call starts on client 2* |
| 10 s | 1.9 | yes | 0 | **NORMAL** | **12** | restored in the first cycle after the call began |
| 12 to 20 s | 2.0 | yes | 0 | NORMAL | 12 | call has 8 Mbit/s of room, no tc commands |
| 21 s | | | | | | *call ends* |
| 22 s | 1.0 | yes | 0 | NORMAL | 12 | M4 averages two samples, so the end shows up a cycle late |
| 24 s | 0.0 | no | 1 | NORMAL | 12 | |
| 26 s | 0.0 | no | 2 | NORMAL | 12 | |
| 28 s | 0.0 | no | 3 | **LENT** | **20** | lent again |

This table is a hand-worked illustration of the rules, not a measurement. Real timings come from scenario S4.

So the call waits at most one poll period (up to 2 s, plus M4's averaging) before bulk is cut back to 12. During that short moment the call still has priority 1 and a guaranteed 6 Mbit/s from HTB, so it isn't starved, only competing for the ceiling.

## 8. Errors and special cases

| Situation | What the code does |
|---|---|
| `update_class` fails while lending | Logs ERROR, stays NORMAL. The next idle cycle tries again |
| `update_class` fails while restoring | Logs ERROR, stays LENT. The next active cycle tries again |
| Whole cycle throws (e.g. nft not readable) | `run_loop` catches it, logs `control cycle failed`, sleeps, carries on |
| New valid policy saved | `apply_policy` + `apply_rules`, then `controller.reset()`: NORMAL, idle_count 0, first sample ignored |
| New policy can't be applied | Old policy re-applied, controller reset with the old values, `policy_error` shown on the dashboard |
| Bad YAML saved | M2 doesn't call M5 at all; old policy keeps running |
| `normal_max_mbps == max_mbps` | Nothing to lend, the controller stays off and logs a warning |
| Ctrl+C or SIGTERM | M4 cleanup, then M3 cleanup, each tried separately |

## 9. The functions, one by one

**`shared_state.update(**fields)`** stores copies of the given fields under a lock.
**`shared_state.add_event(event)`** appends one event and keeps only the newest 50.
**`shared_state.snapshot()`** returns a deep copy of everything, for the dashboard.

**`AdaptiveController.__init__(policy, update_class, log)`** receives M3's `update_class` as a parameter instead of importing it. That's what lets the tests pass in a fake.
**`reset(policy, reason)`** reads the settings again and goes back to NORMAL. It doesn't call tc, because `apply_policy` has just rebuilt the tree with bulk at normal_max.
**`step(class_usage)`** runs one cycle (section 4) and returns the mode.
**`bulk_ceiling()`** returns 20 in LENT and 12 in NORMAL, for the dashboard.
**`_lend()` / `_restore()`** call tc and change the mode only if tc succeeded.
**`_read_mbps(usage, name)`** turns the raw value into a float, or None if it's not usable.

**`DecisionLog.record(msg, old_mode, new_mode, level)`** writes a timestamped line to `decisions.log`, adds `{'t', 'msg'}` to shared_state, and prints it.

**`Manager.start()`** loads the policy, `apply_policy`, `apply_rules`, creates the controller.
**`Manager.on_policy_change(policy)`** is the hot-reload callback given to M2's watcher.
**`Manager.control_cycle()`** gets usage, calls `step`, publishes the dashboard state.
**`Manager.run_loop()`** repeats `control_cycle` every `poll_seconds` and survives errors.
**`Manager.cleanup()`** runs both cleanup functions.

## 10. Example decision log

From a real `python3 main.py --mock` run on the development machine. While it ran, the policy file was edited (`normal_max_mbps` 12 to 10), and the program was then stopped with SIGTERM (handled the same way as Ctrl+C):

```
2026-11-25 22:45:57.744  NORMAL            controller started: mode reset to NORMAL, bulk ceil 12 Mbps (lend to 20 after 3 idle cycles, realtime active above 0.2 Mbps)
2026-11-25 22:45:57.745                    manager running, press Ctrl+C to stop
2026-11-25 22:46:03.746  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 12 -> 20 Mbps
2026-11-25 22:46:11.746  LENT -> NORMAL    realtime active (2.00 Mbps): bulk ceil 20 -> 12 Mbps
2026-11-25 22:46:21.754  NORMAL            policy reloaded: mode reset to NORMAL, bulk ceil 10 Mbps (lend to 20 after 3 idle cycles, realtime active above 0.2 Mbps)
2026-11-25 22:46:29.747  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 10 -> 20 Mbps
2026-11-25 22:46:37.747  LENT -> NORMAL    realtime active (2.00 Mbps): bulk ceil 20 -> 10 Mbps
2026-11-25 22:46:51.748  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 10 -> 20 Mbps
2026-11-25 22:46:54.430                    Ctrl+C received, shutting down
2026-11-25 22:46:54.430                    M4 nft cleanup done
2026-11-25 22:46:54.430                    M3 tc cleanup done
```

Traffic here was simulated by `mocks/mock_nft.py`, so this shows the controller's decisions, not real network behaviour. Lending happened 6 s after start: one ignored first sample plus three idle cycles of 2 s. Times have milliseconds because M1's `run_scenario.py` reads this file to measure how fast the controller reacts in S4/S5.

## 11. Results from the lab (S4 and S5)

*To be filled in from M1's runs. Don't copy numbers from this chapter's example table.*

M1's `run_scenario.py adaptive` reads this module's `decisions.log` and writes the controller timings into `results/adaptive_summary.json` (`restore_s`, `lend_after_call_s`), using the same clock as its measurements. For S5, the manager is started with each of M1's `testbed/policies/s5_*.yaml` in turn.

**S4, call off / on / off.** Expected: bulk 12 to 20 after 3 idle cycles, back to 12 within one or two cycles of the call starting, lent again about 8 s after the call ends.

| Measurement | Value |
|---|---|
| Seconds from call stop to LENT (`lend_after_call_s`) | |
| Seconds from call start to NORMAL (`restore_s`) | |
| Bulk Mbps c1+c3 in NORMAL / in LENT | |

**S5, static 12 vs static 20 vs adaptive.**

| Setup | Bulk Mbps when idle | Call RTT at start (avg / p95) | Call jitter / loss |
|---|---|---|---|
| Static ceil 12 | | | |
| Static ceil 20 (plain HTB) | | | |
| Adaptive | | | |

If adaptive turns out no better than static 20, write that down. Plain HTB borrowing is already good, and that's a valid finding.
