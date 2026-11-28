"""
controller/decision_log.py  (M5)

Every important decision of the controller is written to two places:

    1. decisions.log            -> a plain text file, kept after the program stops
    2. shared_state 'events'    -> the dashboard shows the newest events live

One line in decisions.log looks like:

    2026-11-25 14:03:07.512  NORMAL -> LENT    realtime idle 3 cycles: bulk ceil 12 -> 20 Mbps

M1's run_scenario.py reads this file (parse_decision_line) to time S4/S5, so
keep the format: local time with milliseconds, two spaces, then
"OLD -> NEW" for a mode change, then the message.
"""

import time

import shared_state


class DecisionLog:
    def __init__(self, path="decisions.log", echo=True):
        self.path = path      # file to append to (None = do not write a file)
        self.echo = echo      # also print each event to the terminal

    def record(self, msg, old_mode=None, new_mode=None, level="INFO"):
        """Save one event. old_mode/new_mode are given only for mode changes."""
        now = time.time()

        if old_mode and new_mode and old_mode != new_mode:
            tag = f"{old_mode} -> {new_mode}"
        elif new_mode:
            tag = new_mode
        else:
            tag = ""
        if level != "INFO":
            tag = (level + " " + tag).strip()

        # milliseconds, so M1 can measure "seconds to restore" precisely
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{int(now % 1 * 1000):03d}"
        line = f"{stamp}  {tag:<16}  {msg}"

        # 1. the log file. A full disk or a bad path must not crash the controller.
        if self.path:
            try:
                with open(self.path, "a") as f:
                    f.write(line + "\n")
            except OSError as err:
                print(f"[decision-log] could not write {self.path}: {err}")

        # 2. the dashboard (contract from Team Guide 4.5: {'t': ..., 'msg': ...})
        dashboard_msg = f"[{tag}] {msg}" if tag else msg
        shared_state.add_event({"t": int(now), "msg": dashboard_msg})

        # 3. the terminal, so the demo audience can follow along
        if self.echo:
            print(line, flush=True)
