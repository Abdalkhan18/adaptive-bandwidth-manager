# M5 presentation script (about 2 minutes, demo step 5)

Have open before you start: a terminal in the gateway namespace, the dashboard in the browser, and `tail -f decisions.log` in a second terminal.

---

**[Slide: the problem]**

"I'm M5, the controller. M3 and M4 have shown that we can share the link with fixed rules. But fixed rules force a choice. If downloads are capped at 12 megabits, a call always has room, but when nobody is calling, 8 megabits sit unused. If downloads get all 20, nothing is wasted, but a call that starts has to fight for space first. My job is to get both."

**[Slide: the state machine]**

"There are two modes. In NORMAL, bulk is capped at 12. In LENT, bulk can use 20. Every 2 seconds the program reads how much realtime traffic M4 measured. Above 0.2 megabits counts as a call.

If there's no call for 3 cycles in a row, about 6 seconds, I lend: bulk goes to 20. As soon as one cycle shows a call, I take it back to 12 straight away.

Lending is slow and taking back is fast on purpose. A short pause in a call doesn't give its bandwidth away, and a starting call never waits more than one cycle. That stops the system from flipping back and forth."

**[Live demo]**

Easiest: run M1's `sudo ./testbed/run_scenario.py adaptive` (downloads on c1 and c3 all the time, call on c2 from 30 s to 60 s) and narrate while it runs.

1. Downloads on c1 and c3, no call. "Two downloads are running and there's no call. Watch the badge." After about 6 seconds: "There, LENT. The log says *realtime idle 3 cycles, bulk ceil 12 to 20*. Each download went from about 6 to about 10 megabits, its own limit." (Two downloads on purpose: each client is capped at 10, so one alone wouldn't show the change.)
2. The call starts on c2 at 30 s. "Now the call starts..." Within one or two cycles: "...and we're back in NORMAL, bulk at 12. The call's jitter stays low." Point to the dashboard bars.
3. The call stops at 60 s. "Call's over, and about four cycles later the bandwidth is lent again." (Three idle cycles, plus one because M4 averages two readings.)
4. Afterwards, show `results/adaptive_timeline.png`: "The green and red lines are my controller's decisions, taken from `decisions.log`, on the same clock as M1's measurements."

**[Slide: robustness]**

"A few things keep it safe. If one cycle fails, say tc refuses a command, the error is logged and the loop keeps going; the next cycle tries again. When the policy file changes, the tc tree is rebuilt and the controller goes back to NORMAL, so its idea of the state always matches tc. And Ctrl+C removes all tc and nftables rules, so the gateway is left clean.

All of this is covered by 39 tests that run without root, using fake traffic numbers. Five of them drive the controller with M4's real measuring code and only the nft command faked."

**[Slide: honest result]**

"HTB already lets bulk borrow unused bandwidth by itself, so we compared three setups in scenario S5: a fixed cap of 12, a fixed cap of 20, and adaptive. Our result was: *[say what S5 showed]*."

"That's M5. Questions?"
