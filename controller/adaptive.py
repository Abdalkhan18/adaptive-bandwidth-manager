"""
controller/adaptive.py  (M5)

The "traffic officer": a two-state machine that lends spare bandwidth to the
bulk class while nobody is on a call, and takes it back the moment a call starts.

    States
        NORMAL : bulk ceiling = normal_max_mbps   (e.g. 12 Mbps, calls have headroom)
        LENT   : bulk ceiling = max_mbps          (e.g. 20 Mbps, the whole link)
    (Each client is still capped at its own limit_mbps by M3's leaf class.)

    Each control cycle (every poll_seconds) we get the realtime usage in Mbps.
        realtime > active_threshold_mbps   -> "active" (a call is running)
        otherwise                          -> "idle"

    Transitions
        NORMAL -> LENT    after idle_cycles_before_lend idle cycles IN A ROW
        LENT   -> NORMAL  in the very first cycle where realtime is active

    Lending is slow (we wait several cycles) and restoring is instant. This
    asymmetry stops flapping: one quiet moment in a call is not enough to lend,
    but one busy moment is enough to give the call its headroom back.

This file does not import tc or nft code. It receives the M3 function
update_class() as a parameter, so it can be tested with a fake function and
no root rights.
"""

NORMAL = "NORMAL"
LENT = "LENT"

DEFAULT_THRESHOLD_MBPS = 0.2
DEFAULT_IDLE_CYCLES = 3


class AdaptiveController:
    def __init__(self, policy, update_class, log=None,
                 realtime_class="realtime", bulk_class="bulk"):
        """
        policy        : the policy dict from M2's load_policy()
        update_class  : M3's update_class(name, min_mbps, max_mbps)
        log           : function(msg, old_mode, new_mode, level) - usually DecisionLog.record
        """
        self.update_class = update_class
        self.log = log or _print_log
        self.realtime_class = realtime_class
        self.bulk_class = bulk_class
        self.mode = NORMAL
        self.idle_count = 0
        self.waiting_for_first_sample = True
        self.last_realtime_mbps = 0.0
        self.reset(policy, reason="controller started")

    # ------------------------------------------------------------------ setup

    def reset(self, policy, reason="new policy applied"):
        """
        Read the settings from a (new) policy and go back to NORMAL.

        Called at start-up and every time the policy is re-applied. We do NOT
        call update_class() here: M3's apply_policy() has just rebuilt the whole
        tc tree, and it already puts bulk at normal_max_mbps.
        """
        classes = policy.get("classes", {})
        adaptive = policy.get("adaptive") or {}

        self.threshold = float(adaptive.get("active_threshold_mbps", DEFAULT_THRESHOLD_MBPS))
        self.idle_cycles_needed = int(adaptive.get("idle_cycles_before_lend", DEFAULT_IDLE_CYCLES))

        bulk = classes.get(self.bulk_class)
        if bulk is None or self.realtime_class not in classes:
            # Without both classes there is nothing to balance.
            self.enabled = False
            self.bulk_min = self.bulk_max = self.bulk_normal_max = 0
        else:
            self.bulk_min = bulk["min_mbps"]
            self.bulk_max = bulk["max_mbps"]
            # Team Guide 4.2: if normal_max_mbps is missing it equals max_mbps
            self.bulk_normal_max = bulk.get("normal_max_mbps", bulk["max_mbps"])
            # Lending only makes sense if there is something extra to lend.
            self.enabled = self.bulk_max > self.bulk_normal_max

        self.mode = NORMAL
        self.idle_count = 0
        self.waiting_for_first_sample = True   # M4's first sample is always 0
        self.last_realtime_mbps = 0.0

        if self.enabled:
            self.log(f"{reason}: mode reset to NORMAL, bulk ceil {self.bulk_normal_max} Mbps "
                     f"(lend to {self.bulk_max} after {self.idle_cycles_needed} idle cycles, "
                     f"realtime active above {self.threshold} Mbps)",
                     None, NORMAL, "INFO")
        else:
            self.log(f"{reason}: adaptive lending is OFF (needs '{self.realtime_class}' and "
                     f"'{self.bulk_class}' classes and bulk max_mbps > normal_max_mbps)",
                     None, NORMAL, "WARN")

    # ------------------------------------------------------------ main logic

    def step(self, class_usage):
        """
        Run ONE control cycle.

        class_usage : M4's get_class_usage() result,
                      e.g. {'realtime': 0.3, 'bulk': 11.8, 'default': 0.0}
        Returns the mode after this cycle ('NORMAL' or 'LENT').
        """
        if not self.enabled:
            return self.mode

        realtime = _read_mbps(class_usage, self.realtime_class)
        if realtime is None:
            # Bad or missing number: change nothing rather than guess.
            self.log(f"skipped cycle: bad realtime usage value {class_usage!r}",
                     None, self.mode, "WARN")
            return self.mode
        self.last_realtime_mbps = realtime

        # M4 needs two counter readings to compute a rate, so its first answer
        # is always 0. Counting that 0 as "idle" would make us lend one cycle
        # too early, so the very first sample after a (re)start is ignored.
        if self.waiting_for_first_sample:
            self.waiting_for_first_sample = False
            return self.mode

        # 1. Is a call running right now?
        active = realtime > self.threshold

        # 2. Count idle cycles in a row. Any active cycle starts the count again.
        if active:
            self.idle_count = 0
        else:
            self.idle_count += 1

        # 3. NORMAL -> LENT: only after enough quiet cycles in a row.
        if self.mode == NORMAL and self.idle_count >= self.idle_cycles_needed:
            self._lend()

        # 4. LENT -> NORMAL: at once, in the first active cycle.
        elif self.mode == LENT and active:
            self._restore(realtime)

        # In every other case we do nothing, so tc is only touched on a real change.
        return self.mode

    def bulk_ceiling(self):
        """The bulk ceiling that should be in tc right now (for the dashboard)."""
        return self.bulk_max if self.mode == LENT else self.bulk_normal_max

    # --------------------------------------------------------------- helpers

    def _lend(self):
        try:
            self.update_class(self.bulk_class, self.bulk_min, self.bulk_max)
        except Exception as err:
            # tc refused: stay NORMAL. idle_count is still high, so we simply
            # try again next cycle.
            self.log(f"could not lend bandwidth, staying NORMAL: {err}", None, self.mode, "ERROR")
            return
        self.mode = LENT
        self.log(f"realtime idle {self.idle_count} cycles: bulk ceil "
                 f"{self.bulk_normal_max} -> {self.bulk_max} Mbps", NORMAL, LENT)

    def _restore(self, realtime):
        try:
            self.update_class(self.bulk_class, self.bulk_min, self.bulk_normal_max)
        except Exception as err:
            # Stay LENT so the next active cycle tries the restore again.
            self.log(f"could not restore bulk limit, will retry: {err}", None, self.mode, "ERROR")
            return
        self.mode = NORMAL
        self.log(f"realtime active ({realtime:.2f} Mbps): bulk ceil "
                 f"{self.bulk_max} -> {self.bulk_normal_max} Mbps", LENT, NORMAL)


def _read_mbps(usage, name):
    """Return usage[name] as a float, or None if it is missing or not a sane number."""
    if not isinstance(usage, dict):
        return None
    value = usage.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value < 0:      # value != value is True only for NaN
        return None
    return float(value)


def _print_log(msg, old_mode=None, new_mode=None, level="INFO"):
    print(f"[{level}] {msg}")
