"""Rate-limited console logging for messages the strategy engine would otherwise print on EVERY
pass (the tick-driven loop runs up to ~200 passes/s while a signal persists - e.g. a cooldown or
an entry filter keeps rejecting the same still-valid signal). Added 2026-11-28: the container
has no log rotation, and the old unconditional prints could flood the log."""
from __future__ import annotations

import time
from typing import Dict

_last_printed: Dict[str, float] = {}
DEFAULT_EVERY_S = 10.0


def log_throttled(key: str, message: str, every_s: float = DEFAULT_EVERY_S) -> None:
    """Print `message` unless a message with the same `key` was printed within `every_s` seconds."""
    now = time.monotonic()
    last = _last_printed.get(key)
    if last is not None and now - last < every_s:
        return
    _last_printed[key] = now
    print(message)
