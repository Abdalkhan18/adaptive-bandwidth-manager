"""M2 Policy Engine: loading, validation, and hot-reload watching."""

from policy.loader import PolicyError, load_policy
from policy.validator import validate_policy
from policy.watcher import (
    bind_shared_state,
    get_last_policy_error,
    set_last_policy_error,
    start_watcher,
    watch_policy,
)

__all__ = [
    "PolicyError",
    "load_policy",
    "validate_policy",
    "watch_policy",
    "start_watcher",
    "bind_shared_state",
    "get_last_policy_error",
    "set_last_policy_error",
]