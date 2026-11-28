# Likely instructor questions on M5, with short answers

**1. What does your module actually do?**
It starts the whole system in the right order and runs a loop every 2 seconds. In that loop it reads realtime usage and decides whether downloads may borrow the bandwidth the calls aren't using.

**2. Why not just let HTB borrow? HTB does that already.**
True, HTB lets bulk borrow unused rate on its own. The controller adds one thing: in normal times bulk is held at 12, so a call that starts finds free room immediately instead of pushing a full queue out of the way. Whether that helps measurably is what scenario S5 tests, and we report what we measured.

**3. Why wait 3 cycles before lending but restore after 1?**
Because the two mistakes don't cost the same. Lending too early during a call hurts the call. Restoring too early only costs the download a few seconds of extra speed. So lending is slow and restoring is fast.

**4. What is flapping and how do you prevent it?**
Switching back and forth every cycle. We prevent it with the 3-cycle wait, by resetting the idle count on any activity, and by only calling tc when the mode really changes.

**5. Why is the threshold 0.2 Mbit/s and not 0?**
An idle realtime class still sees a little traffic now and then. A real call uses about 2 Mbit/s, so 0.2 tells the two apart with a big safety margin. It's in the YAML, so it can be tuned.

**6. Why do you ignore the first measurement?**
M4 calculates speed from the difference between two counter readings, so the first answer is always 0. Counting it as idle would lend one cycle too early.

**7. What happens if tc fails when you try to change the ceiling?**
The error is logged, and the mode is not changed, so the program's idea of the state still matches tc. The next cycle tries again.

**8. What if a whole cycle crashes?**
The loop body is inside try/except. The error is written to the log and the loop sleeps and continues. One bad cycle can't stop the controller.

**9. What happens when someone edits policy.yaml while it runs?**
M2's watcher notices within about a second and calls our `on_policy_change`. We rebuild the tc tree and nft rules, then reset the controller to NORMAL with the new settings. If the file is invalid, M2 doesn't call us and the old policy keeps running.

**10. Why reset to NORMAL on a reload?**
`apply_policy` rebuilds the tree with bulk at `normal_max`. If the controller still thought it was LENT, it would be wrong about tc and would never restore. Resetting keeps them in agreement.

**11. Why do you need a lock in shared_state?**
The control loop writes and the Flask dashboard reads from different threads. Without a lock the dashboard could read a half-updated dictionary. `snapshot()` also returns a copy, so the dashboard can't change our data by accident.

**12. There's also a lock in main.py. Why?**
So a policy reload from the watcher thread can't happen in the middle of a control cycle. Otherwise a cycle might use the old policy's numbers on the new tc tree.

**13. How fast does the call get its bandwidth back?**
Within one poll period, so at most about 2 seconds, plus up to one more cycle because M4 averages two samples. During that time the call still has top priority and a guaranteed 6 Mbit/s from HTB.

**14. How did you test without root or a lab?**
The controller receives `update_class` as a parameter, so tests pass in a fake that records the calls. We feed made-up usage sequences and check exactly when it lends and restores. There are also tests for main.py with fake M2/M3/M4, and a `--mock` mode for the whole program.

**15. Do your tests prove the system works on a real network?**
No. They prove the logic and the wiring are right. Real behaviour comes from M1's lab scenarios S4 and S5.

**16. What is in decisions.log?**
One timestamped line per important decision: start, every NORMAL/LENT change with the reason and the old and new ceilings, policy reloads, errors and cleanup. The same events go to the dashboard.

**17. What happens on Ctrl+C?**
The loop stops, then M4's cleanup deletes the nft table and M3's cleanup deletes the tc root qdisc. Each is tried even if the other fails. SIGTERM is treated the same way.

**18. What are the limits of your controller?**
It only knows one realtime and one bulk class. It looks at the class total, not at each client. It reacts within a poll period, not instantly. And the stretch goal, lending one client's unused share to others, isn't done.

**19. How would you change it to lend in steps instead of jumping from 12 to 20?**
Add more modes, or raise the ceiling by a few Mbit/s each idle cycle until it reaches `max_mbps`, and drop straight to `normal_max` on activity. The structure of `step()` stays the same.

**20. Why poll instead of reacting to events?**
tc and nft give us counters, not events. Polling every 2 seconds is simple, cheap and predictable, and it's fast enough for a call that lasts minutes.
