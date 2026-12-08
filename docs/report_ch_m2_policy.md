# Chapter: The Policy Engine and Dashboard (M2)

## 1. Role in the system

M2 is the administrator's interface to the bandwidth manager. Everything the system enforces starts as a few lines of YAML, and everything it does ends up on the dashboard. M2 has three jobs:

1. **Read and validate** the policy, so that a mistake in the file can never reach tc or nftables and never crash the gateway.
2. **Watch** the file and hand every valid edit to the rest of the system while it runs (hot reload).
3. **Show** the live state: per-client and per-class usage, the controller's mode and decisions, and any policy error.

M2's output is the input of every other module. M3 builds the tc tree from the validated policy, M4 builds the nftables rules from it, and M5 reads the adaptive settings from it and feeds the dashboard through `shared_state`.

## 2. The policy language

```yaml
interface: v-lan-gw        # gateway interface facing the clients (we shape its egress = downloads)
total_mbps: 20
poll_seconds: 2

classes:                   # lower priority number = more important
  realtime: {priority: 1, min_mbps: 6, max_mbps: 20}
  bulk:     {priority: 3, min_mbps: 2, max_mbps: 20, normal_max_mbps: 12}

clients:                   # order in the file = client number 1, 2, 3
  - {ip: 10.0.0.2, limit_mbps: 10}
  - {ip: 10.0.0.3, limit_mbps: 10}
  - {ip: 10.0.0.4, limit_mbps: 10}

rules:                     # a rule matches traffic to OR from that port
  - {class: realtime, proto: udp, port: 5202}
  - {class: bulk,     proto: tcp, port: 5201}

adaptive:
  active_threshold_mbps: 0.2
  idle_cycles_before_lend: 3
```

The language describes *intent*, not mechanism. The administrator says "calls are guaranteed 6 Mbit/s, downloads normally get at most 12, each student at most 10". They never write a tc class ID or an nftables mark. Each class has a guaranteed rate (`min_mbps`), a normal ceiling (`normal_max_mbps`) and the ceiling used while lending (`max_mbps`). Each client has a personal limit. Rules map traffic to classes by protocol and port and/or IP address. A rule matches traffic going to *or* from the port, so it works for both download directions. Traffic that matches no rule falls into a built-in default class.

YAML was chosen because it is readable by non-programmers, supports comments, and is parsed safely with `yaml.safe_load`, which only produces plain data and cannot create arbitrary Python objects.

## 3. Validation

`load_policy(path)` reads the file, parses it, and passes the result to `validate_policy`. Any problem raises `PolicyError` with a message naming the field and the value, e.g. `Class 'bulk': requires 0 < min_mbps (13.0) <= normal_max_mbps (12.0) <= max_mbps (20.0) <= total_mbps (20.0)`.

| Area | Rules |
|---|---|
| Link | `total_mbps` required and > 0; `poll_seconds` > 0; interface name 1–15 valid characters |
| Classes | 1–14 classes (hex `f0` is reserved for the default class); no class named `default`; `priority` an integer ≥ 1 |
| Rates | `0 < min_mbps ≤ normal_max_mbps ≤ max_mbps ≤ total_mbps`; missing `normal_max_mbps` = `max_mbps`; sum of class minimums ≤ `total_mbps` |
| Clients | valid IPv4, no duplicates, `0 < limit_mbps ≤ total_mbps`, at most 99 (two-digit numbering) |
| Rules | class must exist; proto `tcp`, `udp` or `any` (any letter case); port 1–65535; at least one of `ip` or `port` |
| Adaptive | `active_threshold_mbps` ≥ 0; `idle_cycles_before_lend` an integer ≥ 1 |
| Unknown keys | a warning, not an error, so a typo in an optional key does not stop the gateway |

The rate rule matters most. tc refuses a class whose ceiling is below its rate, and a sum of guarantees larger than the link cannot be honoured. Checking these in Python gives the administrator a clear message instead of a tc error deep inside M3.

After validation, M2 adds **derived fields** so that M3 and M4 use one source of numbering (Team Guide 4.3). Each class gets `class_num` and `class_id` (`1:10`, `1:20`), and each client gets `client_num`, `client_num_str` (`01`) and per-class `marks` (`leaf_id 1:102`, `mark 0x102`). M3 uses these directly, and a test checks that M3's filters use exactly these marks.

## 4. Hot reload

`watch_policy(path, on_change)` runs in its own thread (started by M5). Every second it compares the file's modification time with the last one it saw. When the time changes:

1. It loads the file, retrying up to three times 0.15 s apart, because editors often save in two steps and a half-written file would otherwise look invalid.
2. **If the file is valid,** it clears any previous error and calls `on_change(new_policy)`. M5 then rebuilds the tc tree and the nftables rules and resets the controller to NORMAL.
3. **If the file is invalid,** it does **not** call `on_change`, so the previous policy keeps running, and publishes the error as `policy_error`, which the dashboard shows as a red banner.

The whole loop is wrapped in an exception handler, so the watcher thread never dies, whatever the file contains. Polling was chosen over filesystem events because it is simple, portable, and fast enough: the guide asks for about 1 s.

## 5. The dashboard

![M2 dashboard](img/m2_dashboard.png)

The dashboard is a Flask application with three routes:

| Route | Returns |
|---|---|
| `/` | the dashboard page |
| `/api/state` | the live state as JSON, taken from M5's `shared_state.snapshot()` (Team Guide 4.5), plus the latest `policy_error` |
| `/api/policy` | the active policy as JSON |

The page polls `/api/state` every two seconds and shows:

- **summary cards:** active throughput, link capacity, allocation state (Lending / Normal), clients
- **a bar per class:** usage against its ceiling, with a tick at the guaranteed minimum and a BORROWING tag when the class is above its guarantee
- **a bar per client:** usage against its limit, turning amber with NEAR LIMIT at 92%
- **the NORMAL/LENT badge** and the controller's event log
- **the active policy**, and a red banner whenever the policy file is invalid

Because Flask runs in a thread next to the control loop, it is started with `use_reloader=False`, and it binds to `0.0.0.0` so the host browser can reach it over the management link at `172.16.0.2:5000`. Before M5 existed, a fallback state provider simulated a NORMAL/LENT cycle, so the dashboard could be built and tested independently. `dashboard/cli.py` shows the same data as a terminal table, the fallback the proposal promised.

## 6. Testing

`tests/test_policy.py` has 31 tests that run without root:

- **7 valid files:** the guide's policy and the three S5 policies; the derived numbering; defaults; the `normal_max_mbps` default; rules with only an `ip`; protocol letter case; unknown keys giving a warning.
- **17 invalid files**, one per rule in section 3, each checking that `PolicyError` is raised *and* that the message names the problem.
- **3 watcher tests:**
  - a valid edit reloads
  - an invalid edit keeps the old policy, sets the error, leaves the thread running, and fixing the file clears the error
  - an unchanged file does nothing
- **4 dashboard tests:** the page is served; `/api/state` reflects `shared_state`; a policy error appears in it; `/api/policy` returns the active policy.

**Lab results** (`docs/recorded_run/`):

| Scenario | Expected | Result |
|---|---|---|
| S6: edit the YAML while running | change live in about 2 s, no restart | new bulk ceiling live in tc **0.2–1.0 s** after saving (4 edits) |
| S7: save an invalid YAML | old policy keeps running, error banner | ✓ old policy kept, banner shown, traffic unaffected |

## 7. Limitations

- The watcher polls once a second, so a change takes up to a second to be noticed.
- A valid but unintended policy (e.g. a limit typed as 1 instead of 10) is accepted. Validation checks consistency, not intent.
- The dashboard is read-only by design: it monitors the system and does not change the network.

## 8. Summary

M2 turns a short, readable YAML file into a validated policy that every other module can trust, adds the derived numbering that keeps tc and nftables in agreement, and applies edits live without ever letting a bad file reach the kernel. The dashboard makes the system's behaviour visible as it happens: who uses how much, which mode the controller is in, and why.
