#!/usr/bin/env python3
"""
enforcer/tc.py  (M3) - the tc enforcer.

Turns a policy (from M2's load_policy) into a real Linux tc tree on the
gateway's LAN interface, changes classes live for M5's controller, and
removes everything again on shutdown.

The tree (Team Guide section 2, numbering scheme 4.3):

    1:     htb root qdisc, unmatched traffic -> 1:f0
    1:1    total link            rate = ceil = total_mbps
    1:c0   one per class         rate = min_mbps, ceil = normal_max_mbps, prio = priority
    1:cnn  one per class+client  rate = max(min/clients, 100 kbit), ceil = client limit
           + fq_codel qdisc underneath (handle cnn:)
           + fw filter: packet mark 0xcnn -> 1:cnn   (marks are set by M4's nftables)
    1:f0   default class         rate = 1 mbit, ceil = total, lowest priority, fq_codel

    c  = class number in file order (realtime = 1, bulk = 2), written in hex
    nn = client number in file order, always two digits (01, 02, ...)

Public interface (Team Guide 4.4):
    apply_policy(policy)                    (re)build the whole tree; safe to call repeatedly
    update_class(name, min_mbps, max_mbps)  change one class live (used by M5)
    get_tc_stats() -> dict                  per-class bytes, packets and drops
    cleanup()                               delete the tree; safe to call repeatedly

Errors: every failed tc command raises TcError with tc's own stderr inside.

Kernels without sch_fq_codel / cls_fw: apply_policy falls back automatically to
pfifo leaves and nft-priority classification (see FEATURES below).

By hand, inside the gateway namespace (from the repo root):
    sudo ip netns exec gw python3 -m enforcer.tc apply policy.yaml
    sudo ip netns exec gw python3 -m enforcer.tc show
    sudo ip netns exec gw python3 -m enforcer.tc stats
    sudo ip netns exec gw python3 -m enforcer.tc set bulk 2 20
    sudo ip netns exec gw python3 -m enforcer.tc cleanup
"""

import json
import re
import subprocess
import sys
import threading

DEFAULT_INTERFACE = "v-lan-gw"
DEFAULT_CLASSID = "1:f0"
ROOT_CLASSID = "1:1"
MIN_LEAF_KBIT = 100          # floor for a leaf's guaranteed rate (Team Guide formula)
DEFAULT_RATE_KBIT = 1000     # default class 1:f0 is guaranteed 1 mbit
HTB_MAX_PRIO = 7             # HTB accepts prio 0..7 only


class TcError(RuntimeError):
    """A tc command failed. The message contains the command and tc's stderr."""


# Leaf qdisc and classifier. The Team Guide's choice is fq_codel + fw filters, and
# that is what the lab VM (Ubuntu 24.04) uses. Some minimal kernels ship without
# the sch_fq_codel or cls_fw modules; then apply_policy falls back:
#   fq_codel -> pfifo     (short FIFO per leaf, no fairness inside the leaf)
#   fw       -> nft-priority: M3's own nftables table 'ip m3_classify' copies the
#               mark into skb->priority (mark 0x201 -> priority 1:201). HTB puts a
#               packet whose priority names one of its leaves straight into that
#               leaf, without any tc filter. Same marks, same leaves.
# (u32 'match mark' was tried first and rejected: kernels built without
# CONFIG_CLS_U32_MARK silently ignore the mark and send everything to one leaf.)
# The fallback is printed and shown in get_tc_stats()['features'].
FEATURES = {"leaf_qdisc": "fq_codel", "filter": "fw"}
_FALLBACK = {"leaf_qdisc": "pfifo", "filter": "nft-priority"}
NFT_TABLE = "m3_classify"


# What apply_policy built, so update_class/get_tc_stats/cleanup know the tree.
# Guarded by _lock because M5 calls update_class from the control loop while
# the policy watcher thread may call apply_policy.
_lock = threading.RLock()
_state = {
    "interface": None,   # e.g. "v-lan-gw"
    "classes": {},       # name -> {classid, rate_kbit, ceil_kbit, prio, leaves: {ip: leaf}}
    "default": None,     # {classid, rate_kbit, ceil_kbit, prio}
    "total_kbit": None,
    "features": None,
    "nft_pairs": [],
}


# --------------------------------------------------------------------------
# Running tc
# --------------------------------------------------------------------------

def run_tc(args):
    """
    Run `tc <args>` and return its stdout.
    Raises TcError (containing tc's stderr) if tc exits with an error.
    tc also prints harmless warnings on stderr with exit code 0
    (e.g. "quantum of class ... is big"); those are ignored.
    """
    cmd = ["tc"] + [str(a) for a in args]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise TcError("the 'tc' command was not found (sudo apt install iproute2)")
    if result.returncode != 0:
        err = (result.stderr or result.stdout).strip()
        raise TcError(f"`{' '.join(cmd)}` failed: {err}")
    return result.stdout


# --------------------------------------------------------------------------
# Numbering and units (the most likely source of bugs, so kept in one place)
# --------------------------------------------------------------------------

def class_id(class_num):
    """Class node id: class 1 -> '1:10', class 2 -> '1:20'. Hex, like all tc ids."""
    return f"1:{class_num:x}0"


def leaf_id(class_num, client_num):
    """Leaf id: class 1, client 2 -> '1:102'."""
    return f"1:{class_num:x}{client_num:02d}"


def mark(class_num, client_num):
    """Packet mark for a leaf, always with 0x: class 1, client 2 -> '0x102'."""
    return f"0x{class_num:x}{client_num:02d}"


def kbit(mbps):
    """Mbps (float) -> whole kbit. tc wants 'kbit'/'mbit'; 'Mbps' means megaBYTES to tc."""
    return int(round(float(mbps) * 1000))


def rate_arg(kbits):
    return f"{int(kbits)}kbit"


def _htb_prio(priority):
    """Policy priority (1 = most important) -> HTB prio, clamped to HTB's 0..7."""
    return max(0, min(int(priority), HTB_MAX_PRIO))


# --------------------------------------------------------------------------
# Planning: policy -> list of tc commands (pure, no root needed, unit-tested)
# --------------------------------------------------------------------------

def _class_numbers(policy):
    """name -> class number. Uses M2's 'class_num' when present, else file order."""
    numbers = {}
    for idx, (name, cfg) in enumerate(policy["classes"].items(), start=1):
        numbers[name] = int(cfg.get("class_num", idx))
    return numbers


def _leaf_qdisc(features):
    if features["leaf_qdisc"] == "fq_codel":
        return ["fq_codel"]
    return ["pfifo", "limit", "100"]          # short FIFO: no fairness inside the leaf


def run_nft(text):
    """Load an nftables script with `nft -f -`; raise TcError with nft's stderr."""
    try:
        result = subprocess.run(["nft", "-f", "-"], input=text, capture_output=True, text=True)
    except FileNotFoundError:
        raise TcError("the 'nft' command was not found (sudo apt install nftables)")
    if result.returncode != 0:
        raise TcError(f"nft failed: {(result.stderr or result.stdout).strip()}")


def nft_classify_script(iface, pairs):
    """nft script for the nft-priority fallback: one rule per (mark, leaf id)."""
    lines = [f"add table ip {NFT_TABLE}", f"delete table ip {NFT_TABLE}",
             f"add table ip {NFT_TABLE}",
             f"add chain ip {NFT_TABLE} to_class "
             "{ type filter hook postrouting priority 0; policy accept; }"]
    for m, lid in pairs:
        lines.append(f'add rule ip {NFT_TABLE} to_class oifname "{iface}" '
                     f"meta mark {m} meta priority set {lid}")
    return "\n".join(lines) + "\n"


def _delete_nft_table():
    try:
        run_nft(f"add table ip {NFT_TABLE}\ndelete table ip {NFT_TABLE}\n")
    except TcError:
        pass                                   # nft missing or nothing there: fine


def plan_tree(policy, features=None):
    """
    Work out the whole tree for a policy.
    Returns (commands, state): commands is a list of tc argument lists in the
    order they must run; state is what update_class/get_tc_stats need later.
    """
    features = features or FEATURES
    iface = policy.get("interface", DEFAULT_INTERFACE)
    total = kbit(policy["total_mbps"])
    clients = policy["clients"]
    n_clients = max(1, len(clients))
    numbers = _class_numbers(policy)

    prios = [_htb_prio(cfg["priority"]) for cfg in policy["classes"].values()]
    default_prio = min(max(prios) + 1, HTB_MAX_PRIO)

    dev = ["dev", iface]
    cmds = [
        ["qdisc", "add", *dev, "root", "handle", "1:", "htb", "default", "f0"],
        ["class", "add", *dev, "parent", "1:", "classid", ROOT_CLASSID,
         "htb", "rate", rate_arg(total), "ceil", rate_arg(total)],
    ]
    leaf_cmds, qdisc_cmds, filter_cmds, nft_pairs = [], [], [], []
    state_classes = {}

    for name, cfg in policy["classes"].items():
        c = numbers[name]
        cid = class_id(c)
        prio = _htb_prio(cfg["priority"])
        rate = kbit(cfg["min_mbps"])
        ceil = kbit(cfg.get("normal_max_mbps", cfg["max_mbps"]))   # bulk starts at normal_max
        ceil = max(ceil, rate)
        cmds.append(["class", "add", *dev, "parent", ROOT_CLASSID, "classid", cid,
                     "htb", "rate", rate_arg(rate), "ceil", rate_arg(ceil), "prio", prio])

        leaves = {}
        leaf_rate = max(kbit(cfg["min_mbps"] / n_clients), MIN_LEAF_KBIT)
        for nn, client in enumerate(clients, start=1):
            nn = int(client.get("client_num", nn))
            lid, m = leaf_id(c, nn), mark(c, nn)
            leaf_ceil = max(kbit(client["limit_mbps"]), leaf_rate)   # ceil must be >= rate
            handle = lid.split(":")[1] + ":"                          # 1:102 -> 102:
            leaf_cmds.append(["class", "add", *dev, "parent", cid, "classid", lid,
                              "htb", "rate", rate_arg(leaf_rate), "ceil", rate_arg(leaf_ceil),
                              "prio", prio])
            qdisc_cmds.append(["qdisc", "add", *dev, "parent", lid, "handle", handle,
                               *_leaf_qdisc(features)])
            if features["filter"] == "fw":
                filter_cmds.append(["filter", "add", *dev, "parent", "1:", "protocol", "ip",
                                    "prio", "1", "handle", m, "fw", "flowid", lid])
            else:
                nft_pairs.append((m, lid))
            leaves[client["ip"]] = {"classid": lid, "mark": m, "rate_kbit": leaf_rate,
                                    "ceil_kbit": leaf_ceil, "prio": prio}

        state_classes[name] = {"classid": cid, "class_num": c, "rate_kbit": rate,
                               "ceil_kbit": ceil, "prio": prio, "leaves": leaves}

    cmds.append(["class", "add", *dev, "parent", ROOT_CLASSID, "classid", DEFAULT_CLASSID,
                 "htb", "rate", rate_arg(DEFAULT_RATE_KBIT), "ceil", rate_arg(total),
                 "prio", default_prio])
    cmds += leaf_cmds
    cmds += qdisc_cmds
    cmds.append(["qdisc", "add", *dev, "parent", DEFAULT_CLASSID, "handle", "f0:",
                 *_leaf_qdisc(features)])
    cmds += filter_cmds

    state = {
        "interface": iface,
        "classes": state_classes,
        "default": {"classid": DEFAULT_CLASSID, "rate_kbit": DEFAULT_RATE_KBIT,
                    "ceil_kbit": total, "prio": default_prio},
        "total_kbit": total,
        "features": dict(features),
        "nft_pairs": nft_pairs,
    }
    return cmds, state


# --------------------------------------------------------------------------
# Public interface
# --------------------------------------------------------------------------

def _delete_root(iface):
    """Delete the root qdisc. Returns False if there was nothing to delete."""
    try:
        run_tc(["qdisc", "del", "dev", iface, "root"])
        return True
    except TcError as err:
        msg = str(err)
        # No tree on the interface: "Cannot delete qdisc with handle of zero"
        # (iproute2 6.x) or "No such file or directory" (older versions).
        if "handle of zero" in msg or "No such file or directory" in msg:
            return False
        raise


def apply_policy(policy):
    """
    (Re)build the whole HTB tree for `policy`. Safe to call repeatedly:
    the old root qdisc is deleted first. Bulk starts at normal_max_mbps,
    which M5 relies on (it resets its mode to NORMAL after every apply).
    If any command fails, the half-built tree is removed and TcError is raised.
    """
    with _lock:
        try:
            return _apply(policy)
        except TcError as err:
            msg = str(err)
            changed = []
            if "qdisc kind is unknown" in msg and FEATURES["leaf_qdisc"] != _FALLBACK["leaf_qdisc"]:
                FEATURES["leaf_qdisc"] = _FALLBACK["leaf_qdisc"]
                changed.append("fq_codel -> pfifo")
            elif "classifier not found" in msg and FEATURES["filter"] != _FALLBACK["filter"]:
                FEATURES["filter"] = _FALLBACK["filter"]
                changed.append("fw -> nft-priority (table ip m3_classify)")
            if not changed:
                raise
            print(f"[M3] kernel lacks a tc module ({msg.split('failed: ')[-1]}); "
                  f"falling back: {', '.join(changed)}")
            return apply_policy(policy)          # may fall back once more for the other one


def _apply(policy):
    """One build attempt with the current FEATURES (caller holds _lock)."""
    cmds, new_state = plan_tree(policy)
    iface = new_state["interface"]
    # The interface may have changed in a reloaded policy: clean the old one too.
    old_iface = _state["interface"]
    if old_iface and old_iface != iface:
        try:
            _delete_root(old_iface)
        except TcError:
            pass
    _delete_root(iface)
    try:
        for args in cmds:
            run_tc(args)
        if new_state["nft_pairs"]:
            run_nft(nft_classify_script(iface, new_state["nft_pairs"]))
        else:
            _delete_nft_table()                  # left over from an earlier fallback run
    except TcError:
        try:
            _delete_root(iface)          # never leave a half-built tree behind
        except TcError:
            pass
        _reset_state()
        raise
    _state.update(new_state)
    return True


def update_class(name, min_mbps, max_mbps):
    """
    Change one class live with `tc class change` (the flow keeps running).
    tc requires the parent, classid and prio to be repeated, so they come
    from what apply_policy built. Leaf rates follow if min_mbps changed.
    """
    with _lock:
        if _state["interface"] is None:
            raise TcError("update_class called before apply_policy")
        if name == "default":
            info, parent = _state["default"], ROOT_CLASSID
        elif name in _state["classes"]:
            info, parent = _state["classes"][name], ROOT_CLASSID
        else:
            known = ", ".join(list(_state["classes"]) + ["default"])
            raise TcError(f"unknown class '{name}' (known: {known})")

        rate, ceil = kbit(min_mbps), kbit(max_mbps)
        if rate <= 0 or ceil <= 0:
            raise TcError(f"rates must be > 0 (got min {min_mbps}, max {max_mbps})")
        if ceil < rate:
            raise TcError(f"ceil ({max_mbps} Mbps) must be >= rate ({min_mbps} Mbps)")

        iface = _state["interface"]
        run_tc(["class", "change", "dev", iface, "parent", parent, "classid", info["classid"],
                "htb", "rate", rate_arg(rate), "ceil", rate_arg(ceil), "prio", info["prio"]])
        old_rate = info["rate_kbit"]
        info["rate_kbit"], info["ceil_kbit"] = rate, ceil

        leaves = info.get("leaves", {})
        if leaves and rate != old_rate:
            leaf_rate = max(int(round(rate / len(leaves))), MIN_LEAF_KBIT)
            for leaf in leaves.values():
                leaf_ceil = max(leaf["ceil_kbit"], leaf_rate)
                run_tc(["class", "change", "dev", iface, "parent", info["classid"],
                        "classid", leaf["classid"], "htb", "rate", rate_arg(leaf_rate),
                        "ceil", rate_arg(leaf_ceil), "prio", leaf["prio"]])
                leaf["rate_kbit"], leaf["ceil_kbit"] = leaf_rate, leaf_ceil
    return True


def cleanup():
    """Delete the root qdisc (and with it the whole tree). Safe to call repeatedly."""
    with _lock:
        iface = _state["interface"] or DEFAULT_INTERFACE
        uses_nft = (_state.get("features") or FEATURES)["filter"] == "nft-priority"
        _delete_root(iface)
        if uses_nft or _state["interface"] is None:
            _delete_nft_table()
        _reset_state()
    return True


def _reset_state():
    _state.update({"interface": None, "classes": {}, "default": None, "total_kbit": None,
                   "features": None, "nft_pairs": []})


def current_ceilings():
    """name -> ceil in Mbps as last set (for debugging; no tc call)."""
    with _lock:
        out = {n: c["ceil_kbit"] / 1000 for n, c in _state["classes"].items()}
        if _state["default"]:
            out["default"] = _state["default"]["ceil_kbit"] / 1000
        return out


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------

_UNITS = {"bit": 1, "kbit": 1e3, "mbit": 1e6, "gbit": 1e9, "tbit": 1e12}


def parse_rate(text):
    """'12Mbit' -> 12000000 bits/s. Accepts bit/Kbit/Mbit/Gbit in any case."""
    m = re.fullmatch(r"([\d.]+)\s*([a-zA-Z]*)", str(text).strip())
    if not m:
        raise ValueError(f"cannot parse rate {text!r}")
    unit = (m.group(2) or "bit").lower()
    if unit not in _UNITS:
        raise ValueError(f"unknown rate unit in {text!r}")
    return float(m.group(1)) * _UNITS[unit]


def parse_class_text(text):
    """
    Parse plain `tc -s class show` output. Ubuntu 24.04's tc (iproute2 6.1)
    ignores -j for 'class show' and prints this text format, so we need it.
    Returns {classid: {bytes, packets, drops, overlimits, rate_mbps, ceil_mbps, parent}}.
    """
    out, current = {}, None
    for line in text.splitlines():
        line = line.strip()
        head = re.match(r"class htb (\S+) (?:root|parent (\S+))", line)
        if head:
            current = {"parent": head.group(2), "bytes": 0, "packets": 0, "drops": 0,
                       "overlimits": 0, "rate_mbps": None, "ceil_mbps": None}
            out[head.group(1)] = current
            r = re.search(r"\brate (\S+)", line)
            c = re.search(r"\bceil (\S+)", line)
            if r:
                current["rate_mbps"] = parse_rate(r.group(1)) / 1e6
            if c:
                current["ceil_mbps"] = parse_rate(c.group(1)) / 1e6
            continue
        sent = re.match(r"Sent (\d+) bytes (\d+) pkt \(dropped (\d+), overlimits (\d+)", line)
        if sent and current is not None:
            current.update(bytes=int(sent.group(1)), packets=int(sent.group(2)),
                           drops=int(sent.group(3)), overlimits=int(sent.group(4)))
    return out


def parse_class_json(data):
    """Parse `tc -j -s class show` (newer iproute2). Same result shape as the text parser."""
    out = {}
    for item in data:
        if item.get("class") not in (None, "htb"):
            continue
        stats = item.get("stats", {})
        entry = {"parent": item.get("parent"),
                 "bytes": int(stats.get("bytes", 0)), "packets": int(stats.get("packets", 0)),
                 "drops": int(stats.get("drops", 0)),
                 "overlimits": int(stats.get("overlimits", 0)),
                 "rate_mbps": None, "ceil_mbps": None}
        for key in ("rate", "ceil"):
            if key in item:
                val = item[key]
                # JSON rates are bytes/s as numbers in iproute2; strings like '12Mbit' are bits.
                bits = val * 8 if isinstance(val, (int, float)) else parse_rate(val)
                entry[f"{key}_mbps"] = bits / 1e6
        out[item.get("handle")] = entry
    return out


def _raw_class_stats(iface):
    text = run_tc(["-j", "-s", "class", "show", "dev", iface])
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return parse_class_json(data)
    except ValueError:
        pass
    return parse_class_text(text)


def get_tc_stats():
    """
    Per-class bytes and drops, for debugging and the report. Example:
      {'realtime': {'classid': '1:10', 'bytes': 1234, 'packets': 9, 'drops': 0,
                    'overlimits': 0, 'rate_mbps': 6.0, 'ceil_mbps': 20.0,
                    'clients': {'10.0.0.2': {'classid': '1:101', 'bytes': ..., ...}}},
       'bulk': {...}, 'default': {...}, 'total': {...}}
    """
    with _lock:
        if _state["interface"] is None:
            raise TcError("get_tc_stats called before apply_policy")
        iface = _state["interface"]
        layout = {name: (c["classid"], {ip: l["classid"] for ip, l in c["leaves"].items()})
                  for name, c in _state["classes"].items()}
    raw = _raw_class_stats(iface)

    def pick(cid):
        entry = dict(raw.get(cid, {"bytes": 0, "packets": 0, "drops": 0, "overlimits": 0,
                                   "rate_mbps": None, "ceil_mbps": None, "missing": True}))
        entry.pop("parent", None)
        entry["classid"] = cid
        return entry

    result = {}
    for name, (cid, leaves) in layout.items():
        result[name] = pick(cid)
        result[name]["clients"] = {ip: pick(lid) for ip, lid in leaves.items()}
    result["default"] = pick(DEFAULT_CLASSID)
    result["total"] = pick(ROOT_CLASSID)
    result["features"] = detect_features(iface)
    return result


def detect_features(iface):
    """Which leaf qdisc and classifier the live tree on `iface` really uses."""
    try:
        qdiscs = run_tc(["qdisc", "show", "dev", iface])
        filters = run_tc(["filter", "show", "dev", iface])
    except TcError:
        return dict(_state.get("features") or FEATURES)
    if not qdiscs and not filters:                   # e.g. a fake tc in tests
        return dict(_state.get("features") or FEATURES)
    return {"leaf_qdisc": "fq_codel" if "fq_codel" in qdiscs else "pfifo",
            "filter": "fw" if " fw " in filters or "fw chain" in filters else "nft-priority"}


# --------------------------------------------------------------------------
# Command line (handy for the demo and for testing by hand)
# --------------------------------------------------------------------------

def _load(path):
    try:
        from policy.loader import load_policy      # M2, when run from the repo root
        return load_policy(path)
    except ImportError:
        import yaml
        with open(path) as f:
            return yaml.safe_load(f)


def _print_stats(stats):
    print(f"{'class':<22}{'classid':<9}{'rate':>8}{'ceil':>8}{'MB sent':>10}{'drops':>8}")
    for name, s in stats.items():
        if name == "features":
            print(f"(leaf qdisc: {s['leaf_qdisc']}, filter: {s['filter']})")
            continue
        def row(label, e):
            rate = f"{e['rate_mbps']:.1f}" if e.get("rate_mbps") is not None else "-"
            ceil = f"{e['ceil_mbps']:.1f}" if e.get("ceil_mbps") is not None else "-"
            print(f"{label:<22}{e['classid']:<9}{rate:>8}{ceil:>8}"
                  f"{e['bytes'] / 1e6:>10.2f}{e['drops']:>8}")
        row(name, s)
        for ip, leaf in s.get("clients", {}).items():
            row(f"  {ip}", leaf)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="M3 tc enforcer")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply", help="build the tree from a policy file")
    a.add_argument("policy", nargs="?", default="policy.yaml")
    a.add_argument("--dry-run", action="store_true", help="print the tc commands only")
    s = sub.add_parser("set", help="change one class: set <name> <min_mbps> <max_mbps>")
    s.add_argument("name"); s.add_argument("min_mbps", type=float); s.add_argument("max_mbps", type=float)
    s.add_argument("--policy", default="policy.yaml")
    st = sub.add_parser("stats", help="per-class bytes and drops")
    st.add_argument("--policy", default="policy.yaml")
    sub.add_parser("show", help="tc -s class show on the interface")
    c = sub.add_parser("cleanup", help="delete the tree")
    c.add_argument("--interface", default=DEFAULT_INTERFACE)
    args = p.parse_args(argv)

    try:
        if args.cmd == "apply":
            policy = _load(args.policy)
            if args.dry_run:
                cmds, _ = plan_tree(policy)
                for cmd in cmds:
                    print("tc " + " ".join(str(x) for x in cmd))
                return 0
            apply_policy(policy)
            print(f"tc tree built on {_state['interface']}")
        elif args.cmd in ("set", "stats"):
            # A new process has no memory of the tree, so rebuild the layout from the
            # policy (without touching tc) and then act on the live tree.
            _, layout = plan_tree(_load(args.policy))
            _state.update(layout)
            if args.cmd == "set":
                update_class(args.name, args.min_mbps, args.max_mbps)
                print(f"{args.name}: rate {args.min_mbps} Mbps, ceil {args.max_mbps} Mbps")
            else:
                _print_stats(get_tc_stats())
        elif args.cmd == "show":
            print(run_tc(["-s", "class", "show", "dev", DEFAULT_INTERFACE]), end="")
        elif args.cmd == "cleanup":
            _state["interface"] = args.interface
            cleanup()
            print(f"tc tree removed from {args.interface}")
    except TcError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
