# M1 presentation script and questions

## Before the demo

- `sudo ./setup_ns.sh` has been run and all five checks said OK.
- `results/baseline.csv` and `results/managed.csv` exist from a good rehearsal, along with their PNGs. If the live run misbehaves, show these.
- Terminal font is large, and the `testbed/` folder is open.

## Script (about 2 minutes at the start, 1 minute at the end)

### Part 1: the lab and the problem (Team Guide demo step 1)

> "I built the lab the rest of the team works in. It's all on one laptop. Each of these names, `gw`, `sw`, `srv`, `c1` to `c3`, is a Linux network namespace, which is basically a separate network stack, so it behaves like a separate machine."

Run: `ip netns list`

> "The clients sit behind a switch, the gateway routes them to a server that stands in for the internet. Downloads leave the gateway through one interface, `v-lan-gw`, and that's where all shaping happens."

> "Virtual links are extremely fast, about 4 gigabits on this laptop, so for the baseline I put a plain 20 megabit limit with one big queue on that interface. That's an ordinary home router: no priorities, no fairness."

Run: `sudo ./run_scenario.py baseline`

> "One row every second. At 5 seconds a download starts on c1: it takes the whole 20 megabits. Watch the RTT column. It was a tenth of a millisecond, now it climbs past 300 milliseconds. At 15 seconds the video call starts on c2. Every call packet now waits a third of a second in the queue behind the download. That's the problem we're solving."

(Ctrl+C after about 25 s is fine. The partial CSV is kept.)

### Part 2: results (demo step 7)

Run: `python3 graphs.py ../results/baseline.csv ../results/managed.csv` and open `comparison.png`.

> "Same traffic, same timeline, twice: left without the manager, right with it. Loaded RTT went from [X] ms to [Y] ms, and call loss from [X]% to [Y]%. The download dropped from [X] to [Y] megabits, because the policy caps each student at 10. That cost is deliberate."

Open `managed_timeline.png`.

> "The dashed lines are events: download start, call start, call stop. You can see exactly when each thing happened and what it did to the numbers. Every value comes from the CSV, which you can open, and you can rerun any scenario with one command."

## Likely questions

**Why namespaces instead of real machines or VMs?**
They're light: six "machines" start in under a second on one laptop, and everyone on the team gets an identical lab. Each one has a real Linux network stack, so tc and nftables behave exactly as on a real router.

**Why did you need the tbf baseline? Isn't that faking the problem?**
veth links have no real speed limit, so nothing would ever congest. A real internet link has a fixed speed and a router with a buffer. tbf at 20 Mbit with a 400 ms queue is a simple model of that. Without it there's no problem to fix.

**What is bufferbloat?**
A router with a big buffer lets TCP fill it, because TCP only slows down when packets are dropped. Every other packet then waits behind that full queue. Our RTT went from about 0.1 ms to about 350 ms just from queueing.

**Why turn off offloads?**
With offloads on, the kernel glues packets into blocks of up to 64 KB. The shaper then sees a few huge packets, so rates come out wrong. Turning them off makes every packet a normal-sized one.

**How do you measure throughput?**
From the kernel's byte counter on each client's interface, read every second. Bytes now minus bytes a second ago, times 8, divided by the exact time between reads. It counts everything the client really received, not what a tool claims to have sent.

**How do you measure jitter and loss?**
iperf3 numbers every UDP packet of the fake call. The receiver sees which numbers are missing (loss) and how much the spacing between packets varies (jitter). Because we use `-R`, the client is the receiver, so the client's own report contains them.

**The baseline had high RTT but low jitter. Isn't that strange?**
No. Jitter is the change in delay. When the queue is always full, every packet is delayed by about the same 350 ms, so the delay is huge but steady. That's why we also measure RTT with ping.

**Why three server addresses?**
An iperf3 server runs one test at a time. Three clients downloading together need three servers, and they all have to use port 5201 so the policy classifies them as bulk. Different addresses with the same port solves both.

**How do you know your numbers are honest?**
Throughput comes from kernel counters, not from our own calculations of what should happen. Every raw ping reply is saved, so the averages and the 95th percentile can be recomputed. The parsers are unit-tested against real iperf3 and ping output. The CSV is written every second, so a crash still leaves the data up to that point.

**What happens if something fails during a run?**
Clean-up is in a `finally` block: the flows and servers are stopped and the baseline limit is removed, even on Ctrl+C. `teardown.sh` can be run any number of times and removes everything.

**Could the baseline mode delete the manager's tc tree by accident?**
No. It refuses to start if an HTB tree is on the interface, and when it finishes it only deletes the qdisc if it's its own tbf.

**What are the limitations?**
Everything shares one CPU, which is fine at 20 Mbit/s. Per-second values can land one row late because iperf3's clock and ours aren't aligned. Ping measures the client's path, not the call packets themselves. And the baseline is one particular router model; a smaller buffer would show more loss and less delay.

**What would you add with more time?**
Repeating each scenario several times automatically and reporting the spread. (The "seconds to restore" for S4 is already calculated: the runner reads M5's decision log and lines it up with the measurements.)

**How do you know when the controller changed mode?**
M5 writes every NORMAL/LENT change to `decisions.log` with a millisecond timestamp. After a managed run, `run_scenario.py` reads the lines from that run's time window, saves them next to the CSV, and the graphs draw them as green and red lines.

**Why do two clients download in the adaptive scenario?**
Each client is capped at 10 Mbit/s by its own leaf class. The controller moves the bulk class ceiling between 12 and 20, and one download stuck at 10 would never show that. Two downloads show about 12 in NORMAL and about 20 in LENT.
