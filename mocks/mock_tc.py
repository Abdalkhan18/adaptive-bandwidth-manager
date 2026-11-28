"""Mock of M3's tc enforcer. It only remembers the ceilings it was given."""

ceilings = {}        # class name -> current ceil in Mbps
calls = []           # every update_class call, for tests and debugging


def apply_policy(policy):
    ceilings.clear()
    for name, cfg in policy["classes"].items():
        ceilings[name] = cfg.get("normal_max_mbps", cfg["max_mbps"])


def update_class(name, min_mbps, max_mbps):
    calls.append((name, min_mbps, max_mbps))
    ceilings[name] = max_mbps


def get_tc_stats():
    return {name: {"ceil_mbps": c} for name, c in ceilings.items()}


def cleanup():
    ceilings.clear()
