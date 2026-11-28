"""Hot-reload file watcher for policy.yaml with half-save retries and error retention."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from policy.loader import PolicyError, load_policy

logger = logging.getLogger(__name__)

_state_lock = threading.Lock()
_bound_shared_state: Any = None
_last_policy_error: str | None = None


def bind_shared_state(shared_state: Any) -> None:
    """Optionally bind M5's shared_state object so policy_error updates automatically."""
    global _bound_shared_state
    with _state_lock:
        _bound_shared_state = shared_state
        if shared_state is not None and hasattr(shared_state, "update"):
            shared_state.update(policy_error=_last_policy_error)


def get_last_policy_error() -> str | None:
    """Return the latest policy reload error message (None if current file is valid)."""
    with _state_lock:
        return _last_policy_error


def set_last_policy_error(error_msg: str | None, shared_state: Any = None) -> None:
    """Record policy_error locally and push to shared_state if available."""
    global _last_policy_error
    with _state_lock:
        _last_policy_error = error_msg
        target_state = shared_state if shared_state is not None else _bound_shared_state
    if target_state is not None and hasattr(target_state, "update"):
        try:
            target_state.update(policy_error=error_msg)
        except Exception as exc:  # pragma: no cover
            logger.error("Failed updating shared_state.policy_error: %s", exc)


def _load_with_retry(
    path: Path,
    retries: int = 3,
    retry_delay: float = 0.15,
) -> dict[str, Any]:
    """Retry briefly on empty/half-saved files before raising PolicyError."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            return load_policy(path)
        except PolicyError as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(retry_delay)
    assert last_exc is not None
    raise last_exc


def watch_policy(
    path: str | Path,
    on_change: Callable[[dict[str, Any]], None],
    shared_state: Any = None,
    on_error: Callable[[str], None] | None = None,
    poll_interval: float = 1.0,
    stop_event: threading.Event | None = None,
) -> None:
    """Poll `path` every `poll_interval` seconds and call `on_change(policy)` on valid edits.

    - Keeps the previous valid policy active if an edit introduces invalid YAML.
    - Publishes `policy_error` for the dashboard on failure and clears it on recovery.
    - Retries briefly if an editor is mid-save.
    - Never dies on unexpected exceptions.
    """
    policy_path = Path(path)
    last_mtime: float | None = None

    try:
        last_mtime = os.stat(policy_path).st_mtime
    except OSError:
        last_mtime = None

    while stop_event is None or not stop_event.is_set():
        if stop_event is not None:
            if stop_event.wait(poll_interval):
                break
        else:
            time.sleep(poll_interval)

        try:
            try:
                current_mtime = os.stat(policy_path).st_mtime
            except FileNotFoundError:
                err_msg = f"Policy file missing: {policy_path}"
                if get_last_policy_error() != err_msg:
                    logger.error(err_msg)
                    set_last_policy_error(err_msg, shared_state=shared_state)
                    if on_error:
                        on_error(err_msg)
                continue
            except OSError as exc:
                logger.warning("stat() failed on %s: %s", policy_path, exc)
                continue

            if last_mtime is not None and current_mtime == last_mtime:
                continue

            # File timestamp changed: attempt reload with short retry for atomic/partial writes
            last_mtime = current_mtime
            try:
                new_policy = _load_with_retry(policy_path)
            except PolicyError as exc:
                err_msg = str(exc)
                logger.error("Rejected invalid policy update (keeping active policy): %s", err_msg)
                set_last_policy_error(err_msg, shared_state=shared_state)
                if on_error:
                    on_error(err_msg)
                continue

            # Valid policy loaded: clear any prior error and invoke callback
            set_last_policy_error(None, shared_state=shared_state)
            logger.info("Reloaded valid policy from %s", policy_path)
            on_change(new_policy)

        except Exception as exc:
            # Guarantee watcher thread never dies
            logger.exception("Unexpected error in policy watcher loop: %s", exc)


def start_watcher(
    path: str | Path,
    on_change: Callable[[dict[str, Any]], None],
    shared_state: Any = None,
    on_error: Callable[[str], None] | None = None,
    poll_interval: float = 1.0,
) -> tuple[threading.Thread, threading.Event]:
    """Convenience helper to launch `watch_policy` in a daemon background thread."""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=watch_policy,
        args=(path, on_change),
        kwargs={
            "shared_state": shared_state,
            "on_error": on_error,
            "poll_interval": poll_interval,
            "stop_event": stop_event,
        },
        name="policy-watcher",
        daemon=True,
    )
    thread.start()
    return thread, stop_event