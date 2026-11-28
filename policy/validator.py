"""Schema validation, default population, and derived-field enrichment for policy.yaml."""

from __future__ import annotations

import copy
import ipaddress
import logging
import re
import warnings
from typing import Any

logger = logging.getLogger(__name__)


class PolicyError(Exception):
    """Raised when policy.yaml is missing, malformed, or violates schema rules."""


_TOP_LEVEL_KEYS = {
    "interface",
    "total_mbps",
    "poll_seconds",
    "classes",
    "clients",
    "rules",
    "adaptive",
}
_CLASS_KEYS = {"priority", "min_mbps", "max_mbps", "normal_max_mbps"}
_CLIENT_KEYS = {"ip", "limit_mbps"}
_RULE_KEYS = {"class", "proto", "port", "ip"}
_ADAPTIVE_KEYS = {"active_threshold_mbps", "idle_cycles_before_lend"}
_VALID_PROTOS = {"tcp", "udp", "any"}
_IFACE_PATTERN = re.compile(r"^[a-zA-Z0-9_.-]{1,15}$")


def _warn_unknown_keys(mapping: dict[str, Any], allowed: set[str], context: str) -> None:
    for key in mapping:
        if key not in allowed:
            msg = f"Unknown key '{key}' in {context} (ignored)"
            warnings.warn(msg, UserWarning, stacklevel=3)
            logger.warning(msg)


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _is_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def _validate_ipv4(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PolicyError(f"{context}: IP address must be a non-empty string")
    raw_ip = value.strip()
    try:
        addr = ipaddress.IPv4Address(raw_ip)
    except ipaddress.AddressValueError as exc:
        raise PolicyError(f"{context}: invalid IPv4 address '{value}'") from exc
    return str(addr)


def validate_policy(raw_data: Any) -> dict[str, Any]:
    """Validate raw parsed YAML data, populate defaults, and attach derived fields.

    Derived fields added for M3/M4/M5 convenience (while preserving all base keys):
      - Each class gets: 'normal_max_mbps', 'class_num' (1-based), 'class_id' ('1:c0')
      - Each client gets: 'client_num' (1-based), 'client_num_str' ('01'), and
        'marks': {class_name: {'leaf_id': '1:cnn', 'mark': '0xcnn', 'mark_int': int}}
      - Each rule gets: 'proto' normalized to lowercase ('tcp' | 'udp' | 'any')
    """
    if not isinstance(raw_data, dict):
        raise PolicyError("Policy file must contain a YAML mapping at the top level")

    data = copy.deepcopy(raw_data)
    _warn_unknown_keys(data, _TOP_LEVEL_KEYS, "top-level policy")

    # 1. Interface & global numeric settings
    interface = data.get("interface", "v-lan-gw")
    if not isinstance(interface, str) or not _IFACE_PATTERN.match(interface):
        raise PolicyError(
            f"Invalid interface '{interface}': must be a valid Linux interface name (1-15 chars)"
        )

    if "total_mbps" not in data:
        raise PolicyError("Missing required field: 'total_mbps'")
    total_mbps = data["total_mbps"]
    if not _is_number(total_mbps) or total_mbps <= 0:
        raise PolicyError(f"'total_mbps' must be a number > 0 (got {total_mbps!r})")
    total_mbps = float(total_mbps)

    poll_seconds = data.get("poll_seconds", 2)
    if not _is_number(poll_seconds) or poll_seconds <= 0:
        raise PolicyError(f"'poll_seconds' must be a number > 0 (got {poll_seconds!r})")
    poll_seconds = float(poll_seconds)

    # 2. Traffic classes (preserving YAML file order for numbering scheme 1:c0)
    raw_classes = data.get("classes")
    if not isinstance(raw_classes, dict) or len(raw_classes) == 0:
        raise PolicyError("'classes' must be a non-empty mapping of traffic classes")
    if len(raw_classes) > 14:
        raise PolicyError("Maximum of 14 custom classes supported (class 15 / 0xf0 is reserved for default)")

    validated_classes: dict[str, dict[str, Any]] = {}
    min_sum = 0.0

    for idx, (class_name, cfg) in enumerate(raw_classes.items(), start=1):
        if not isinstance(class_name, str) or not class_name.strip():
            raise PolicyError(f"Class name at position {idx} must be a non-empty string")
        if class_name.strip().lower() == "default":
            raise PolicyError("'default' is a built-in class (1:f0) and cannot be defined in 'classes'")
        if not isinstance(cfg, dict):
            raise PolicyError(f"Class '{class_name}' configuration must be a mapping")

        _warn_unknown_keys(cfg, _CLASS_KEYS, f"class '{class_name}'")

        if "priority" not in cfg:
            raise PolicyError(f"Class '{class_name}' is missing required field 'priority'")
        priority = cfg["priority"]
        if not _is_int(priority) or priority < 1:
            raise PolicyError(f"Class '{class_name}': 'priority' must be an integer >= 1")

        if "min_mbps" not in cfg or "max_mbps" not in cfg:
            raise PolicyError(f"Class '{class_name}' must define both 'min_mbps' and 'max_mbps'")

        min_mbps = cfg["min_mbps"]
        max_mbps = cfg["max_mbps"]
        normal_max_mbps = cfg.get("normal_max_mbps", max_mbps)

        for field_name, val in (
            ("min_mbps", min_mbps),
            ("normal_max_mbps", normal_max_mbps),
            ("max_mbps", max_mbps),
        ):
            if not _is_number(val) or val <= 0:
                raise PolicyError(
                    f"Class '{class_name}': '{field_name}' must be a number > 0 (got {val!r})"
                )

        min_mbps = float(min_mbps)
        normal_max_mbps = float(normal_max_mbps)
        max_mbps = float(max_mbps)

        if not (min_mbps <= normal_max_mbps <= max_mbps <= total_mbps):
            raise PolicyError(
                f"Class '{class_name}': requires 0 < min_mbps ({min_mbps}) <= "
                f"normal_max_mbps ({normal_max_mbps}) <= max_mbps ({max_mbps}) <= "
                f"total_mbps ({total_mbps})"
            )

        min_sum += min_mbps
        class_hex = f"{idx:x}"
        validated_classes[class_name] = {
            "priority": priority,
            "min_mbps": min_mbps,
            "normal_max_mbps": normal_max_mbps,
            "max_mbps": max_mbps,
            "class_num": idx,
            "class_id": f"1:{class_hex}0",
        }

    if min_sum > total_mbps + 1e-9:
        raise PolicyError(
            f"Sum of class minimums ({min_sum:g} Mbps) exceeds total_mbps ({total_mbps:g} Mbps)"
        )

    # 3. Clients (preserving YAML file order for client number 01, 02, ...)
    raw_clients = data.get("clients")
    if not isinstance(raw_clients, list) or len(raw_clients) == 0:
        raise PolicyError("'clients' must be a non-empty list of client entries")
    if len(raw_clients) > 99:
        raise PolicyError("Maximum of 99 clients supported by the 0xcnn numbering scheme")

    seen_ips: set[str] = set()
    validated_clients: list[dict[str, Any]] = []

    for idx, entry in enumerate(raw_clients, start=1):
        if not isinstance(entry, dict):
            raise PolicyError(f"Client #{idx} must be a mapping with 'ip' and 'limit_mbps'")
        _warn_unknown_keys(entry, _CLIENT_KEYS, f"client #{idx}")

        if "ip" not in entry or "limit_mbps" not in entry:
            raise PolicyError(f"Client #{idx} must define both 'ip' and 'limit_mbps'")

        client_ip = _validate_ipv4(entry["ip"], f"Client #{idx}")
        if client_ip in seen_ips:
            raise PolicyError(f"Duplicate client IP address: '{client_ip}'")
        seen_ips.add(client_ip)

        limit_mbps = entry["limit_mbps"]
        if not _is_number(limit_mbps) or limit_mbps <= 0:
            raise PolicyError(
                f"Client '{client_ip}': 'limit_mbps' must be a number > 0 (got {limit_mbps!r})"
            )
        limit_mbps = float(limit_mbps)
        if limit_mbps > total_mbps:
            raise PolicyError(
                f"Client '{client_ip}': 'limit_mbps' ({limit_mbps:g}) cannot exceed "
                f"total_mbps ({total_mbps:g})"
            )

        nn_str = f"{idx:02d}"
        marks: dict[str, dict[str, Any]] = {}
        for cname, cinfo in validated_classes.items():
            c_hex = f"{cinfo['class_num']:x}"
            hex_code = f"{c_hex}{nn_str}"
            marks[cname] = {
                "leaf_id": f"1:{hex_code}",
                "mark": f"0x{hex_code}",
                "mark_int": int(hex_code, 16),
            }

        validated_clients.append(
            {
                "ip": client_ip,
                "limit_mbps": limit_mbps,
                "client_num": idx,
                "client_num_str": nn_str,
                "marks": marks,
            }
        )

    # 4. Classification rules
    raw_rules = data.get("rules", [])
    if raw_rules is None:
        raw_rules = []
    if not isinstance(raw_rules, list):
        raise PolicyError("'rules' must be a list of rule mappings")

    validated_rules: list[dict[str, Any]] = []
    for idx, rule in enumerate(raw_rules, start=1):
        if not isinstance(rule, dict):
            raise PolicyError(f"Rule #{idx} must be a mapping")
        _warn_unknown_keys(rule, _RULE_KEYS, f"rule #{idx}")

        target_class = rule.get("class")
        if not isinstance(target_class, str) or target_class not in validated_classes:
            valid_names = ", ".join(validated_classes.keys())
            raise PolicyError(
                f"Rule #{idx}: unknown or missing class '{target_class}' (valid classes: {valid_names})"
            )

        raw_proto = rule.get("proto", "any")
        if not isinstance(raw_proto, str) or raw_proto.strip().lower() not in _VALID_PROTOS:
            raise PolicyError(
                f"Rule #{idx}: invalid proto '{raw_proto}' (must be one of: tcp, udp, any)"
            )
        proto = raw_proto.strip().lower()

        has_port = "port" in rule and rule["port"] is not None
        has_ip = "ip" in rule and rule["ip"] is not None

        if not has_port and not has_ip:
            raise PolicyError(f"Rule #{idx}: at least one of 'ip' or 'port' is required")

        clean_rule: dict[str, Any] = {
            "class": target_class,
            "proto": proto,
        }

        if has_port:
            port = rule["port"]
            if not _is_int(port) or not (1 <= port <= 65535):
                raise PolicyError(
                    f"Rule #{idx}: 'port' must be an integer between 1 and 65535 (got {port!r})"
                )
            clean_rule["port"] = port

        if has_ip:
            clean_rule["ip"] = _validate_ipv4(rule["ip"], f"Rule #{idx}")

        validated_rules.append(clean_rule)

    # 5. Adaptive controller parameters
    raw_adaptive = data.get("adaptive", {})
    if raw_adaptive is None:
        raw_adaptive = {}
    if not isinstance(raw_adaptive, dict):
        raise PolicyError("'adaptive' must be a mapping")
    _warn_unknown_keys(raw_adaptive, _ADAPTIVE_KEYS, "adaptive")

    active_threshold = raw_adaptive.get("active_threshold_mbps", 0.2)
    if not _is_number(active_threshold) or active_threshold < 0:
        raise PolicyError(
            f"'adaptive.active_threshold_mbps' must be a number >= 0 (got {active_threshold!r})"
        )

    idle_cycles = raw_adaptive.get("idle_cycles_before_lend", 3)
    if not _is_int(idle_cycles) or idle_cycles < 1:
        raise PolicyError(
            f"'adaptive.idle_cycles_before_lend' must be an integer >= 1 (got {idle_cycles!r})"
        )

    return {
        "interface": interface,
        "total_mbps": total_mbps,
        "poll_seconds": poll_seconds,
        "classes": validated_classes,
        "clients": validated_clients,
        "rules": validated_rules,
        "adaptive": {
            "active_threshold_mbps": float(active_threshold),
            "idle_cycles_before_lend": idle_cycles,
        },
    }