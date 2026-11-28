# M3 presentation: tc enforcer (about 1.5 minutes, demo step 3)

Have open before you start: a terminal inside the gateway (`sudo ip netns exec gw bash`, in the repo root), with the manager already running from M2's step.

---

## Slide 1: From rules to the kernel

**Title:** The tc enforcer: turning the policy into a real queue

- The policy says *what*; M3 makes the Linux kernel *do* it
- `tc` = Linux traffic control, on the gateway's LAN interface `v-lan-gw`
- We shape downloads (gateway -> clients): tc can only shape outgoing traffic
- Four functions: `apply_policy`, `update_class`, `get_tc_stats`, `cleanup`

**Say:** "I'm M3. M2 showed the rules as YAML. My part turns those rules into something the Linux kernel enforces on every packet going to the clients. Linux does this with tc, traffic control, and I build a tree of queues with it."

## Slide 2: HTB + fq_codel

**Title:** Lanes with a guaranteed width, fair queueing inside each lane

(Show the tree diagram from `docs/README_M3.md`.)

- **HTB**: each class has a **rate** (guaranteed) and a **ceil** (most it may borrow)
  - realtime: 6 guaranteed, up to 20 · bulk: 2 guaranteed, up to 12 (20 when lent)
- One leaf per class *and* client (`1:cnn`), capped at the client's limit (10 Mbit)
- **fq_codel** in every leaf: one flow can't hog the leaf, and queues stay short (target 5 ms)
- M4's mark `0x102` -> filter -> leaf `1:102`. Same numbers everywhere, always hex

**Say:** "HTB gives each lane a guaranteed width, the rate, and a width it may widen to when others are empty, the ceil. A call is always guaranteed 6 megabits, however big the download. Inside each lane, fq_codel gives every flow its own small queue and keeps delay short. M4 stamps each packet with a number, and my filters use that number to put it in the right lane."

## Demo (step 3)

```bash
tc -s class show dev v-lan-gw          # or the tidier view:
python3 -m enforcer.tc stats
```

**Say, pointing at the output:**

1. "Here's the tree from the slide: realtime is 1:10, bulk is 1:20, and each client has its own leaf under them."
2. With a download running on c1: "The bytes are going up in 1:201, bulk for client 1, and nowhere else. So M4's marks and my filters agree."
3. "Bulk's ceiling is 12 megabits right now. M5 will raise it to 20 live in a moment, with the same command shown on the next line, and the download won't even notice."

   ```bash
   watch -n1 'tc class show dev v-lan-gw | grep "1:20 "'   # leave running during M5's part
   ```

Hand over: "M4 will show how those marks get onto the packets."

## Slide 3: Robust by design

**Title:** Safe to rebuild, safe to change, always cleans up

- `apply_policy` deletes the old tree first; if any command fails, it removes the half tree and reports tc's own error
- `update_class` = `tc class change`: the live connection keeps flowing
- `cleanup` can run any number of times; Ctrl+C leaves the interface as it was
- 30 tests without root + 1 real-kernel test; verified with real traffic (a download lands in its own leaf and stops at 10 Mbit/s); tc quirks we found and handled: JSON output missing on Ubuntu 24.04, prio only works on leaves (range 0..7), "no qdisc" delete errors

---

## Likely questions

**Why HTB and not just a tbf limit?**
tbf is one bucket for everything; that's our baseline, and it shows the problem. HTB has classes with guarantees and borrowing, so a call is protected and idle bandwidth isn't wasted.

**What's the difference between rate and ceil?**
Rate is guaranteed. Ceil is the most a class may reach by borrowing from its parent when others aren't using their share.

**Why fq_codel inside the leaves?**
HTB decides how much a leaf may send, but inside the leaf packets would still wait in one FIFO, so one TCP flow could build a long queue (bufferbloat). fq_codel separates flows and drops early when packets wait too long, so delay stays low.

**Why one leaf per client *and* class?**
So each client's limit is enforced and two clients in the same class share fairly. The downside: the limit applies per class, not across classes. That's in the report as a limitation.

**Why is the default class needed?**
Packets that match no rule (ping, DNS) have mark 0 and still need a queue. `htb default f0` sends them to `1:f0`. Without it they would skip shaping entirely.

**Why is `f0` hex? What happens if you mix hex and decimal?**
tc class IDs are always hex. If M4 marked `257` (decimal for 0x101) and I filtered on `0x101`, it would work by luck; if one side wrote `101` meaning decimal, it would land in a different or non-existent class. So marks are always written with `0x`, and a test checks our marks equal M4's.

**Does changing the ceiling interrupt the download?**
No. `tc class change` edits the class in place; queued packets and the TCP connection stay.

**What if tc fails halfway through building the tree?**
We delete the half-built tree and raise the error with tc's message. M5 catches it and re-applies the previous policy.

**Why do you need to repeat parent and prio in `tc class change`?**
tc rejects the change otherwise (Team Guide, M3 step 4). We remember them from when the tree was built, so M5 only has to pass the class name and the two numbers.

**Why can't you shape uploads?**
tc only shapes egress. Uploads arrive on the gateway's LAN side as ingress; shaping them would need an IFB device. Our problem is downloads, so we shape `v-lan-gw` egress.

**How do you know it works?**
Unit tests compare our commands with the guide's hand-written tree; a real-kernel test builds and checks the tree; and in the lab `tc -s class show` shows bytes in the right leaf, a single download stops at 10 Mbit/s, and two clients split evenly.
