#!/usr/bin/env python3
"""
testbed/graphs.py  -  M1 charts from run_scenario.py CSV files (no root needed).

    python3 graphs.py ../results/baseline.csv ../results/managed.csv

For every CSV:  <name>_timeline.png
    top     throughput per client over time (Mbit/s)
    middle  ping RTT of the call client (ms)
    bottom  call jitter (ms) and call packet loss (%)
    dashed vertical lines mark the events (call start, bulk stop, ...)
    solid green/red lines mark M5's NORMAL->LENT / LENT->NORMAL changes,
    when <name>_decisions.csv exists (managed runs)

With two or more CSVs:  comparison.png
    before/after bars: bulk throughput, loaded RTT (avg, p95), call jitter, call loss
"""

import argparse
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")            # draw to files; no screen needed
import matplotlib.pyplot as plt

from run_scenario import CSV_FIELDS, read_csv, read_ping_samples, summarize

CLIENT_COLORS = {"c1": "#1f77b4", "c2": "#ff7f0e", "c3": "#2ca02c"}


def _series(rows, col):
    """(times, values) for one column, skipping empty cells."""
    xs, ys = [], []
    for r in rows:
        if r.get(col, "") != "":
            xs.append(float(r["time_s"]))
            ys.append(float(r[col]))
    return xs, ys


def load(path):
    """Read and check one result CSV."""
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"{path}: file not found")
    rows = read_csv(path)
    if not rows:
        raise ValueError(f"{path}: no data rows")
    missing = [c for c in CSV_FIELDS if c not in rows[0]]
    if missing:
        raise ValueError(f"{path}: not a run_scenario CSV (missing {', '.join(missing)})")
    return rows


def mark_events(ax, rows, label=False):
    """Dashed vertical line at every event; text label only on the top chart."""
    for r in rows:
        if r["event"]:
            t = float(r["time_s"])
            ax.axvline(t, color="grey", linestyle="--", linewidth=0.8)
            if label:
                ax.text(t, 1.01, r["event"], rotation=90, fontsize=7, va="bottom", ha="center",
                        transform=ax.get_xaxis_transform())


def load_decisions(path):
    """M5 mode changes from <name>_decisions.csv -> [(time_s, 'LENT' or 'NORMAL')]."""
    path = Path(path)
    if not path.is_file():
        return []
    return [(float(r["time_s"]), r["to"]) for r in read_csv(path) if r.get("to")]


def mark_decisions(ax, decisions, label=False):
    """Solid line at every controller mode change: green = lent, red = restored."""
    for t, to in decisions:
        ax.axvline(t, color="green" if to == "LENT" else "red", linewidth=1.2, alpha=0.7)
        if label:
            ax.text(t, 0.98, f"-> {to}", rotation=90, fontsize=7, va="top", ha="right",
                    color="green" if to == "LENT" else "red", transform=ax.get_xaxis_transform())


def timeline(rows, title, out_png, decisions=()):
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(10, 8.5), sharex=True,
                                        gridspec_kw={"height_ratios": [2, 1, 1]})

    for c, color in CLIENT_COLORS.items():
        xs, ys = _series(rows, f"{c}_mbps")
        if any(y > 0.05 for y in ys):           # skip clients that received nothing
            ax1.plot(xs, ys, label=f"{c} received", color=color)
    xs, ys = _series(rows, "call_mbps")
    if xs:
        ax1.plot(xs, ys, label="call (iperf3)", color="black", linestyle=":")
    ax1.set_ylabel("Throughput (Mbit/s)")
    ax1.set_ylim(bottom=0)
    ax1.legend(loc="upper right", fontsize=8)
    ax1.grid(alpha=0.3)

    xs, ys = _series(rows, "ping_rtt_ms")
    ax2.plot(xs, ys, color="purple", marker=".", markersize=3)
    ax2.set_ylabel("Ping RTT (ms)")
    ax2.set_ylim(bottom=0)
    ax2.grid(alpha=0.3)

    xs, ys = _series(rows, "call_jitter_ms")
    ax3.plot(xs, ys, color="teal", label="jitter (ms)")
    ax3.set_ylabel("Call jitter (ms)")
    ax3.set_ylim(bottom=0)
    ax3.grid(alpha=0.3)
    loss = ax3.twinx()
    xs, ys = _series(rows, "call_loss_pct")
    loss.bar(xs, ys, color="red", alpha=0.35, width=0.8, label="loss (%)")
    loss.set_ylabel("Call loss (%)", color="red")
    loss.set_ylim(bottom=0)
    ax3.set_xlabel("Time (s)")

    for i, ax in enumerate((ax1, ax2, ax3)):
        mark_events(ax, rows, label=(i == 0))
        mark_decisions(ax, decisions, label=(i == 0))
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


COMPARE = [   # (summary key(s), chart title, unit)
    (["c1_bulk_avg_mbps", "c2_bulk_avg_mbps", "c3_bulk_avg_mbps"], "Bulk throughput", "Mbit/s"),
    (["rtt_loaded_avg_ms"], "RTT under load (avg)", "ms"),
    (["rtt_loaded_p95_ms"], "RTT under load (p95)", "ms"),
    (["call_jitter_avg_ms"], "Call jitter (avg)", "ms"),
    (["call_loss_avg_pct"], "Call loss (avg)", "%"),
    (["restore_s"], "Restore after call", "s"),     # call start -> M5 LENT->NORMAL (S4/S5)
]


def metric(summary, keys):
    vals = [summary.get(k) for k in keys if summary.get(k) is not None]
    return sum(vals) if vals else None      # bulk: sum of the clients' averages


def comparison(runs, out_png):
    """runs: list of (label, summary). One small bar chart per metric."""
    fig, axes = plt.subplots(1, len(COMPARE), figsize=(3.2 * len(COMPARE), 4))
    labels = [lbl for lbl, _ in runs]
    colors = plt.cm.tab10.colors
    for ax, (keys, name, unit) in zip(axes, COMPARE):
        values = [metric(s, keys) for _, s in runs]
        bars = ax.bar(range(len(runs)), [v or 0 for v in values],
                      color=[colors[i % 10] for i in range(len(runs))])
        for b, v in zip(bars, values):
            ax.text(b.get_x() + b.get_width() / 2, b.get_height(),
                    "n/a" if v is None else f"{v:.2f}", ha="center", va="bottom", fontsize=8)
        ax.set_xticks(range(len(runs)))
        ax.set_xticklabels(labels, rotation=20, fontsize=8)
        ax.set_title(name, fontsize=10)
        ax.set_ylabel(unit)
        ax.margins(y=0.15)
    fig.suptitle("Before / after comparison")
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def main(argv=None):
    ap = argparse.ArgumentParser(description="M1 graphs from run_scenario CSV files")
    ap.add_argument("csv", nargs="+", help="result CSV files (first = 'before')")
    ap.add_argument("--out", type=Path, help="output folder (default: next to the first CSV)")
    args = ap.parse_args(argv)

    out_dir = args.out or Path(args.csv[0]).resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    runs = []
    for p in args.csv:
        try:
            rows = load(p)
        except (ValueError, KeyError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        stem = Path(p).stem
        samples = read_ping_samples(Path(p).with_name(f"{stem}_ping.csv"))
        summary = summarize(rows, samples)
        # restore_s is not in the CSV rows; take it from the run's summary file
        sum_file = Path(p).with_name(f"{stem}_summary.json")
        if sum_file.is_file():
            summary["restore_s"] = json.loads(sum_file.read_text()).get("restore_s")
        decisions = load_decisions(Path(p).with_name(f"{stem}_decisions.csv"))
        png = out_dir / f"{stem}_timeline.png"
        timeline(rows, f"{stem}  (mode: {rows[0]['mode']})", png, decisions)
        print(f"wrote {png}")
        runs.append((stem, summary))

    if len(runs) >= 2:
        png = out_dir / "comparison.png"
        comparison(runs, png)
        print(f"wrote {png}")
        print(f"\n{'metric':24s}" + "".join(f"{lbl:>14s}" for lbl, _ in runs))
        for keys, name, unit in COMPARE:
            vals = [metric(s, keys) for _, s in runs]
            print(f"{name + ' (' + unit + ')':24s}" +
                  "".join(f"{'n/a' if v is None else f'{v:.2f}':>14s}" for v in vals))
    return 0


if __name__ == "__main__":
    sys.exit(main())
