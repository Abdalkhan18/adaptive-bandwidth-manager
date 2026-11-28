"""YAML policy loader."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from policy.validator import PolicyError, validate_policy

__all__ = ["PolicyError", "load_policy"]


def load_policy(path: str | Path) -> dict[str, Any]:
    """Read, parse, validate, and enrich a YAML policy file.

    Raises PolicyError with a clear message if the file cannot be read,
    contains invalid YAML syntax, or fails schema validation.
    """
    policy_path = Path(path)
    try:
        content = policy_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise PolicyError(f"Policy file not found: {policy_path}") from exc
    except OSError as exc:
        raise PolicyError(f"Unable to read policy file '{policy_path}': {exc}") from exc

    if not content.strip():
        raise PolicyError(f"Policy file '{policy_path}' is empty")

    try:
        raw_data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise PolicyError(f"YAML syntax error in '{policy_path}': {exc}") from exc

    return validate_policy(raw_data)