"""Local rate limits (TOOLS-PLAN 2a). Kei policy has no rate field; the worker owns these.

Only validated proposals spend the budget: a refused or empty answer costs nothing.
A limit hit is a refusal before Kei is asked. The active-item cap
(``MAX_ACTIVE_ITEMS``) is checked by the worker against the store; the
one-pending-confirmation cap is the store's (a new proposal replaces the old).
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable

WRITE_SPACING_S = 10.0
CALLS_PER_HOUR = 30
HOUR_S = 3600.0
MAX_ACTIVE_ITEMS = 20
"""Active workflows plus reminders."""


class RateLimiter:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        write_spacing_s: float = WRITE_SPACING_S,
        calls_per_hour: int = CALLS_PER_HOUR,
    ) -> None:
        self._clock = clock
        self._write_spacing_s = write_spacing_s
        self._calls_per_hour = calls_per_hour
        self._calls: deque[float] = deque()
        self._last_write: float | None = None

    def admit(self, *, write: bool) -> bool:
        """Spend one call (and the write slot for a write). ``False`` means refuse."""
        now = self._clock()
        while self._calls and now - self._calls[0] >= HOUR_S:
            self._calls.popleft()
        if len(self._calls) >= self._calls_per_hour:
            return False
        if (
            write
            and self._last_write is not None
            and now - self._last_write < self._write_spacing_s
        ):
            return False
        self._calls.append(now)
        if write:
            self._last_write = now
        return True
