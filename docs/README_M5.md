# M5: Adaptive controller and integration

M5 is the part that starts everything and makes the decisions. It loads the policy, asks M3 and M4 to set up tc and nftables, then every `poll_seconds` it looks at how much realtime traffic there is and decides whether the bulk class may borrow extra bandwidth.

## Files

| File | What it does |
|---|---|
| `main.py` | Start-up order, policy hot reload, the control loop, cleanup on Ctrl+C |
| `shared_state.py` | Thread-safe dictionary the dashboard reads (`update`, `add_event`, `snapshot`) |
| `controller/adaptive.py` | The NORMAL/LENT state machine |
| `controller/decision_log.py` | Writes each decision to `decisions.log` and to the dashboard event list |
| `mocks/` | Fake M2/M3/M4 with the same function names, for running M5 without root |
| `tests/` | 39 unit and integration tests, no root needed (5 of them run only when M4 is in the repo) |
| `docs/example_decisions.log` | A real log from a `--mock` run (with a live policy edit) |

## Running it

Real lab, inside the gateway namespace (needs M2, M3, M4 in the same repo):

```bash
sudo ip netns exec gw ./venv/bin/python main.py
```

On its own, with simulated traffic and no root:

```bash
python3 main.py --mock --no-dashboard
```

Useful options:

| Option | Meaning |
|---|---|
| `--policy FILE` | policy file, default `policy.yaml` |
| `--log FILE` | decision log, default `decisions.log` |
| `--mock` | use `mocks/` instead of the real modules |
| `--no-dashboard` | don't start the Flask thread |
| `--port N` | dashboard port, default 5000 |
| `--cycles N` | stop after N cycles (for tests) |
| `--poll S` | override `poll_seconds` (for tests) |

Ctrl+C (or `kill`, which sends SIGTERM) runs M4 `cleanup()` and then M3 `cleanup()`. Each one is tried even if the other fails.

## Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

What they cover:

- `test_adaptive.py`: the state machine with fake usage numbers. Lending happens on exactly the 3rd idle cycle, restoring happens on the first active cycle, a short call blip restarts the count, no repeated `update_class` calls, tc failures are retried, bad usage values are skipped, policy reset, missing `normal_max_mbps`.
- `test_shared_state.py`: copies are independent, events are trimmed, 8 threads writing at once lose nothing.
- `test_main_integration.py`: `main.py` wiring with fake modules. Start-up order, lend/restore through the loop, dashboard state shape, a crashing cycle doesn't stop the loop, policy reload and failed reload, functions that return `False` instead of raising, cleanup, and one full `main()` run with `mocks/`.
- `test_with_real_m4.py`: the controller driven by M4's real `nft.py` and `usage.py`, with only the `nft` command and the clock faked. Skipped when M4 isn't in the repo.

These tests check M5's logic and wiring. They do not prove anything about real tc or nftables behaviour; that comes from M1's scenarios S4 and S5 in the lab.

## Policy settings M5 reads

```yaml
poll_seconds: 2
classes:
  realtime: {priority: 1, min_mbps: 6, max_mbps: 20}
  bulk:     {priority: 3, min_mbps: 2, max_mbps: 20, normal_max_mbps: 12}
adaptive:
  active_threshold_mbps: 0.2
  idle_cycles_before_lend: 3
```

If `normal_max_mbps` equals `max_mbps` (or is missing), there's nothing to lend, so the controller stays NORMAL and logs a warning. If the `adaptive` section is missing, the defaults are 0.2 Mbps and 3 cycles.

## What the dashboard gets

`shared_state.snapshot()` returns the shape from Team Guide 4.5, plus two extra keys M2 may use or ignore: `idle_count` (current idle streak) and `policy` (the active policy dict, for `/api/policy`).

```python
{'time': 1764106245, 'mode': 'LENT', 'total_mbps': 20, 'idle_count': 4,
 'clients': {'10.0.0.2': {'mbps': 9.7, 'limit_mbps': 10}, ...},
 'classes': {'realtime': {'mbps': 0.0, 'min': 6, 'ceil': 20},
             'bulk':     {'mbps': 19.4, 'min': 2, 'ceil': 20}},
 'events': [{'t': 1764106245, 'msg': '[NORMAL -> LENT] realtime idle 3 cycles: bulk ceil 12 -> 20 Mbps'}],
 'policy_error': None,
 'policy': {...}}
```

## Known limits

- The controller only knows about one realtime class and one bulk class (named `realtime` and `bulk`).
- It decides from the class total, so one client's call protects everybody. That's intended.
- Usage numbers are only as good as M4's counters; with a 2 s poll, a call is noticed within one or two cycles.
- The stretch goal (lending an idle client's share to other clients) isn't implemented.
