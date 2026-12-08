# How to present the Adaptive Bandwidth Manager

Everything for presentation day: setup, the 8-minute run sheet, what each person says, the numbers to quote, the backup plan, and the questions to expect.

---

## 1. The story in 30 seconds

On a shared internet link, one big download eats the bandwidth and video calls stutter. We built a traffic manager for a Linux gateway:

- **M2:** the admin writes rules in `policy.yaml`.
- **M4:** nftables marks and counts every packet.
- **M3:** Linux `tc` (HTB + fq_codel) shares the link fairly.
- **M5:** a controller lends spare bandwidth to downloads and takes it back the moment a call starts.
- **M1:** the lab and the measurements prove it works.

**What we show live:** first the problem (the download hogs the link, delay goes up ~190×), then the manager on (the call is clean, every student stops at their limit), then the adaptive part (LENT ↔ NORMAL), hot reload, and the measured results.

---

## 2. What to bring and set up (do this the day before)

**Hardware:** one laptop running **Ubuntu 24.04**, natively or in a VM (VirtualBox / VMware / UTM, 2 CPUs, 4 GB RAM). WSL2 often lacks the tc modules, so avoid it. Plus an HDMI adapter.

**One-time setup on that laptop:**

```bash
git clone https://github.com/Abdalkhan18/adaptive-bandwidth-manager.git
cd adaptive-bandwidth-manager
sudo ./start_demo.sh
```

The script installs anything missing, builds the 6-namespace lab and starts the console. Open **http://localhost:8080** and put the browser in full screen (F11).

**Rehearse once, end to end,** with the run sheet below (takes about 10 minutes):

```bash
sudo ./start_demo.sh --stop     # afterwards: stop everything, remove the lab
```

**Record a backup video** of one good rehearsal (Ubuntu: `Ctrl+Shift+Alt+R`, or OBS). The Team Guide asks for one.

**Before you present:** re-run the scenarios once on this laptop so the Results tab shows *its* numbers. Use the **M1 · results** tab → choose a scenario → **Run scenario** (S1 then S2, then S4). Each takes 40 to 90 s.

---

## 3. The console at a glance

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ Adaptive Bandwidth Manager        ● Lab  ● Link: managed  ● Manager  [LENT]  │ ← status + big mode badge
├───────────────┬──────────────────────────────────────────────────────────────┤
│ Walkthrough   │  c1  c2  c3  bulk ceiling  call jitter  call loss  ping RTT  │ ← live numbers
│ 1 Baseline M1 │  ┌ Throughput per client ┐  ┌ Call quality ┐                 │ ← live charts (2 min)
│ 2 Policy   M2 │  └───────────────────────┘  └──────────────┘                 │
│ ...           │  [Build lab] [Baseline on] [Start manager] [⬇ c1] [☎ c2] ... │ ← all buttons
│ (steps + their│  M3 tc tree | M4 nft | M5 decisions | M2 policy | M1 results │ ← one tab per member
│  buttons)     │                                                              │
└───────────────┴──────────────────────────────────────────────────────────────┘
```

- The **left column is the walkthrough**: the seven steps in order, each with a short title, a module tag (M1–M5) and its buttons. Use the ← → arrow keys to highlight the current step. Nothing to read out is shown on screen; what to say is in section 4 of this file, so learn it or keep it on your phone.
- Traffic buttons show the **seconds left** while they run. Click again to stop.
- **Link** says what shapes the network: `baseline 20 Mbit` (the problem) or `managed (HTB)` (our system).

---

## 4. The 8-minute run sheet

Start state: the console is open on step 1, the lab is built, nothing else is running. Each speaker clicks their own buttons, or one person drives while the others talk.

### Step 1 · M1 · The lab and the problem (≈1:15)

| Click | Say | Point at |
|---|---|---|
| **Baseline on** | "This is our lab: six Linux network namespaces on one laptop, a gateway, a switch, a server and three students. Right now the link is a plain 20 Mbit line with no priorities, like a cheap home router." | Link pill: *baseline 20 Mbit* |
| **Ping c2** | "c2 keeps pinging the server so we can see delay." | ping RTT ≈ 0.06 ms |
| **Download c1** | "Now c1 starts a big download…" | c1 jumps to ~18–19 Mbit/s |
| **Call c2** | "…and c2 joins a video call." | **ping RTT jumps to ~10+ ms, about 190× worse**; call jitter ~30× up |

> "The download fills the router's queue, so every call packet waits behind it. That's bufferbloat, and it's why calls stutter."

### Step 2 · M2 · The policy and the dashboard (≈1:00)

| Click | Say | Point at |
|---|---|---|
| **Stop traffic**, **Baseline off**, **Start manager** | "Now we switch our system on." | Manager pill green, badge **NORMAL** |
| **Policy** | "The admin only writes this YAML: calls are guaranteed 6 Mbit, downloads normally get at most 12, each student is capped at 10. My code validates every field, so a typo can never crash the gateway." | `policy.yaml` |
| **Dashboard** | "And this is the dashboard: live per-student bars, the mode and the event log, updated every 2 seconds." | M2 dashboard tab |

### Step 3 · M3 · The tc tree (≈1:15)

| Click | Say | Point at |
|---|---|---|
| **tc tree** | "My part turns the policy into a real Linux queue tree with `tc`. HTB gives each class a guaranteed rate and a ceiling it can borrow up to: realtime 6 guaranteed, bulk 2 guaranteed and capped at 12. Each student has their own leaf under each class, capped at 10, with fq_codel inside so one flow can't hog the queue." | `1:10` realtime, `1:20` bulk, leaves `1:101…1:203` |
| **Download c1** | "Watch the bytes: they land in 1:201, bulk for client 1, and nowhere else. And c1 now stops at 10 Mbit, its limit." | MB sent grows only in `1:201`; c1 ≈ 10.0 |
| — | "The bulk ceiling is 12 right now. M5 will change it live without interrupting the download." | `bulk 1:20 … ceil 12.0` |

### Step 4 · M4 · Marks and counters (≈0:45)

| Click | Say | Point at |
|---|---|---|
| **nft rules** | "Before a packet leaves, my nftables rules stamp it with a number: class and client. 0x201 means bulk, client 1. M3's tree reads exactly that number. A second chain counts bytes per client and per class, and that's what the controller reads every 2 seconds." | `mark_pkts` chain (sport 5201 → 0x2nn); `acct` counters growing |

### Step 5 · M5 · The adaptive controller (≈1:30)

| Click | Say | Point at |
|---|---|---|
| **Download c1**, **Download c3** | "Two students download, no call." | after ~6 s: badge **LENT**, ceiling **12 → 20**, c1 and c3 go from ~6 to **~10 each** |
| — | "Every 2 seconds I read realtime usage. Three idle cycles and I lend the spare bandwidth to downloads." | dashed ceiling line steps up |
| **Call c2** | "Now a call starts…" | within 1–2 s: **NORMAL**, ceiling back to 12, c1/c3 ≈ 6, call jitter tiny |
| **Decisions** | "Lending is slow, restoring is fast, on purpose: a call never waits more than one cycle, and the system doesn't flap." | `NORMAL -> LENT`, `LENT -> NORMAL` lines |
| **Call c2** again (stops it) | "Call over: about 8 seconds later the bandwidth is lent again." | badge back to LENT |

### Step 6 · M2 · Hot reload and a broken file (≈0:45)

| Click | Say | Point at |
|---|---|---|
| **Ceiling 12 → 10** | "I change the policy while everything runs: normal ceiling 12 down to 10. No restart." | in ~2 s: ceiling **10**, downloads ~5 each, log: *policy reloaded* |
| **Invalid YAML** | "And if someone saves a broken file…" | **red banner**, traffic unaffected |
| **Restore** | "…the old policy keeps running until it's fixed." | banner disappears, ceiling 12 |

### Step 7 · M1 · Results and summary (≈1:00)

| Click | Say | Point at |
|---|---|---|
| **Results** | "Here are the measured results. Under a full download, the manager cut ping delay from 11.5 ms to 0.06 ms, and call jitter from about 1 ms to 0.03 ms. Each student stops at their limit, three downloads split the link evenly, and bandwidth is taken back about one second after a call starts." | the table + `baseline_vs_managed.png` + `adaptive_timeline.png` |
| — | "Our honest finding from S5: HTB already protects the call by itself. The controller's value is getting most of the throughput of an uncapped link while keeping 8 Mbit of headroom whenever a call is active." | `s5_comparison.png` |
| **Stop everything** | "Stopping the manager removes every rule, so the gateway is left exactly as it was. Thank you, questions?" | Link pill: unshaped |

---

## 5. Numbers to quote (recorded with the real code)

| Measurement | Without manager (S1) | With manager (S2) |
|---|---|---|
| Ping delay during a download | **11.5 ms** (p95 13.6) | **0.06 ms** (p95 0.07) |
| Call jitter | 0.97 ms | 0.03 ms |
| Call loss | 0 % | 0 % |
| c1 download | 18.8 Mbit/s (takes everything) | 9.97 Mbit/s (its 10 Mbit limit) |

| Scenario | Result |
|---|---|
| S3: three students download | 6.63 / 6.64 / 6.63 Mbit/s: a fair split |
| S4: adaptive | call starts → restored in **1.1 s**; call ends → lent again after ~9 s |
| S5: static 12 / static 20 / adaptive | bulk 12.0 / 19.1 / 16.4 Mbit/s; call clean in all three |
| S6: edit the policy while running | new ceiling live in tc 0.2–1.0 s after saving, no restart |
| M4 accuracy vs iperf3 | download +3.5 %, call +2.2 % (target ±10 %) |

These are in `docs/recorded_run/`. Replace them with the numbers from your own laptop after the rehearsal run (section 2).

---

## 6. Backup plan (if something breaks on the day)

| Problem | Do this |
|---|---|
| Lab laptop won't work at all | Open the **online simulation**: https://abdalkhan18.github.io/adaptive-bandwidth-manager/ on any computer. Same console, same walkthrough, labelled *SIMULATION MODE*; its Results tab shows the real recorded runs. Say clearly that it's the simulation. |
| No internet either | Double-click `presenter/static/index.html` from the zip. The simulation runs offline. |
| Want to show the real thing anyway | Play the backup video of your rehearsal. |
| A button shows a red error | Read it out; it says what to do (e.g. "build the lab first", "stop the manager first"). |
| Numbers look stuck | Click **Stop all**, then **Stop** (manager), then start again. Worst case: `sudo ./start_demo.sh --stop` and `sudo ./start_demo.sh`. |
| "Port 8080 in use" | `sudo ./start_demo.sh` restarts the console; or `sudo pkill -f presenter/app.py`. |
| Downloads far above 20 Mbit/s | Nothing is shaping the link (Link: *unshaped*). Click **Baseline on** or **Start manager**. |

---

## 7. Questions you will probably get

Each member has a full list: [M1](docs/M1_presentation.md), [M3](docs/M3_presentation.md), [M5](docs/instructor_questions.md). The most likely ones:

| Question | Short answer | Who |
|---|---|---|
| Why namespaces and not real machines? | Six isolated network stacks on one laptop, start in under a second, identical for everyone; tc and nftables behave exactly as on a real router. | M1 |
| Why is the baseline needed? | veth links are ~10 Gbit/s, so nothing congests. The 20 Mbit baseline recreates a slow internet link and shows the problem we solve. | M1 |
| What happens with a bad YAML file? | It's rejected with a clear message; the old policy keeps running; the dashboard shows a banner. | M2 |
| HTB rate vs ceil? | Rate is guaranteed; ceil is the most a class can reach by borrowing unused bandwidth. | M3 |
| Why fq_codel? | Inside each leaf it separates flows and drops early when packets wait too long, so delay stays low (no bufferbloat). | M3 |
| Why only downloads? | tc only shapes outgoing traffic; downloads leave the gateway towards the students. Uploads would need an IFB device. | M3 |
| Why per class *and* client? | So each student's limit is enforced and students in a class share fairly. Limitation: the limit applies per class, not across classes. | M3 |
| How does tc know which packet is which? | M4 marks it `0xcnn` (class, client) in nftables; tc reads the mark and puts it in leaf `1:cnn`. | M4 |
| sport vs dport? | Downloads come *from* the server port, so we match `sport` towards the client; the opposite direction uses `dport`. | M4 |
| How accurate is the measurement? | Byte counters → Mbit/s every 2 s, averaged over two readings. Measured against iperf3: download +3.5 %, call +2.2 % (M4 counts packet headers too, iperf3 only the data). | M4 |
| Why wait 3 cycles to lend but restore at once? | A short pause in a call shouldn't give its bandwidth away, and a starting call should never wait. That prevents flapping. | M5 |
| Doesn't HTB already borrow by itself? | Yes, and S5 shows it. Our controller adds a *normal* cap (12) so a call always starts with headroom, and lifts it only when no call is active. | M5 |
| What if tc fails during a change? | The error is logged, the loop keeps running and retries next cycle; the mode only changes if tc succeeded. | M5 / M3 |

---

## 8. Sharing with the team

- **Repo:** https://github.com/Abdalkhan18/adaptive-bandwidth-manager. Everyone clones it; branch `m3-enforcer` is M3's work for the PR review.
- **Zip:** `adaptive-bandwidth-manager.zip` has the same content (code, docs, recorded results, offline simulation). Unzip and read `README.md`, then this file.
- Each member: rehearse your step with the console, and read your own `docs/` presentation file for the questions.
