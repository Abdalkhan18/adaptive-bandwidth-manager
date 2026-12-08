# M2: Policy engine and dashboard

M2 is the admin's interface. The admin writes the rules in `policy.yaml`; M2 loads and checks every value, notices when the file is edited (hot reload), and shows the live state of the system on a web dashboard.

## Files

```
policy/
  loader.py      load_policy(path): read, parse (yaml.safe_load), validate
  validator.py   validate_policy(): every rule, defaults, derived fields; PolicyError
  watcher.py     watch_policy(path, on_change): polls the file every 1 s, reloads valid edits
dashboard/
  app.py         Flask app: /  /api/state  /api/policy
  templates/index.html   the dashboard page (polls /api/state every 2 s)
  cli.py         the same view as a terminal table (fallback)
tests/
  test_policy.py 31 tests, no root
```

## Interface (Team Guide 4.4)

| Function | What it does |
|---|---|
| `load_policy(path) -> dict` | Reads and validates the file. Raises `PolicyError` with a clear message if anything is wrong. |
| `watch_policy(path, on_change)` | Checks the file's modification time every second. Valid edit: calls `on_change(policy)` and clears the error. Invalid edit: keeps the old policy and publishes `policy_error` for the dashboard. Retries 3 times (0.15 s apart) on half-saved files. Never dies on an exception. |
| Flask `app` | `/` = dashboard page, `/api/state` = live state from M5's `shared_state.snapshot()`, `/api/policy` = the active policy. |

## Validation rules

- `total_mbps` required, a number > 0; `poll_seconds` > 0.
- 1 to 14 classes (`f0` is reserved for default); no class may be called `default`.
- Each class: `priority` an integer ≥ 1; `0 < min_mbps ≤ normal_max_mbps ≤ max_mbps ≤ total_mbps`. If `normal_max_mbps` is missing it equals `max_mbps`.
- Sum of class minimums ≤ `total_mbps`.
- Clients: valid IPv4, no duplicates, `0 < limit_mbps ≤ total_mbps`, at most 99.
- Rules: class must exist; proto `tcp`, `udp` or `any` (any case); port 1–65535; at least `ip` or `port`.
- `active_threshold_mbps` ≥ 0; `idle_cycles_before_lend` an integer ≥ 1.
- Unknown keys: a warning, not an error.

Derived fields added for M3/M4: each class gets `class_num` and `class_id` (`1:10`); each client gets `client_num`, `client_num_str` (`01`) and per-class `marks` (`leaf_id 1:102`, `mark 0x102`).

## Running

```bash
python3 -m dashboard.app --policy policy.yaml      # standalone, no root: http://localhost:5000
python3 main.py --mock                              # with M5's simulated traffic
sudo ip netns exec gw ./venv/bin/python main.py     # real lab: http://172.16.0.2:5000
python3 -m dashboard.cli                            # terminal view
```

## Tests

`python3 -m unittest tests.test_policy -v`: 31 tests, no root.

- **7 good files:** the guide's policy and the S5 policies; derived numbering; defaults; `normal_max_mbps` default; rules with only `ip`; proto case; unknown keys warn.
- **17 bad files:** missing or empty file; YAML syntax error; not a mapping; bad `total_mbps`; min > normal_max; max > total; sum of minimums > total; class named `default`; bad priority; invalid and duplicate IPs; client limit > total; unknown class; bad proto and port; rule with neither ip nor port; bad adaptive values; no clients.
- **Watcher:** a valid edit reloads; an invalid edit keeps the old policy, sets the error and the thread stays alive, and fixing the file clears it; an unchanged file does nothing.
- **Dashboard:** the page is served; `/api/state` comes from `shared_state`; `policy_error` is shown; `/api/policy` works.

## Measured (recorded run, `docs/recorded_run/`)

- **S6:** the new ceiling was live in tc 0.2–1.0 s after saving `policy.yaml`, with no restart.
- **S7:** an invalid file keeps the old policy running and shows the error banner.

## Limits

- The watcher polls (1 s) rather than using filesystem events: simple and portable, at the cost of up to 1 s delay.
- The dashboard is read-only by design: it monitors, it doesn't change the network.
