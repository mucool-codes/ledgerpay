"""Retry schedule: 7 attempts in total, so 6 waits, with jitter (spec: about 10 s, 1 min,
5 min, 30 min, 2 h, 6 h, then the dead-letter topic)."""

from __future__ import annotations

import random
from collections.abc import Sequence

MAX_ATTEMPTS = 7
DEFAULT_DELAYS: tuple[float, ...] = (10, 60, 300, 1800, 7200, 21600)
JITTER = 0.2  # +/- 20 percent


def delay_after(
    failed_attempt: int,
    delays: Sequence[float] = DEFAULT_DELAYS,
    rng: random.Random | None = None,
) -> float:
    """Seconds to wait after attempt number ``failed_attempt`` (1-based) failed."""
    base = delays[min(failed_attempt, len(delays)) - 1]
    r = rng or random
    return base * (1 + r.uniform(-JITTER, JITTER))
