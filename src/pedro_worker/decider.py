"""The time limits of the decision who takes a phrase (``routing.send_or_drop``).

Moshi is silent until the decision, so it gets little time. While the model is down it gets even
less: each phrase is tried, but nobody waits long for it. A phrase without a decision in time is
never run later. Its call may go on, only to notice that the model is back: the first call after
a restart is slower than the short limit, and would otherwise be cut off every time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .answers import Exchange
from .model import ChoosingModel, ModelError
from .send_or_drop import Choice

logger = logging.getLogger(__name__)


class Decider:
    def __init__(self, limit_s: float, down_s: float) -> None:
        self._limit_s, self._down_s = limit_s, down_s
        self.down = False
        """The last decision failed or was too late."""
        self._late: asyncio.Task[Choice] | None = None

    async def choose(
        self, model: ChoosingModel, text: str, last: Exchange | None, most_s: float
    ) -> Choice | None:
        """``None``: no decision, so nothing runs."""
        limit = min(self._down_s if self.down else self._limit_s, most_s)
        call = asyncio.create_task(self._call(model, text, last, retry=not self.down))
        try:
            await asyncio.wait({call}, timeout=limit)
        except asyncio.CancelledError:
            call.cancel()
            raise
        if call.done():
            try:
                choice = call.result()
            except (ModelError, TimeoutError) as exc:
                logger.warning("no choice for a phrase (%s), so nothing runs", exc)
                self.down = True
                return None
            self.down = False
            return choice
        logger.warning("no choice for a phrase in %.1f s, so nothing runs", limit)
        self.down = True
        if self._late is None or self._late.done():
            self._late = call
            call.add_done_callback(self._came_late)
        else:
            call.cancel()
        return None

    async def _call(
        self, model: ChoosingModel, text: str, last: Exchange | None, *, retry: bool
    ) -> Choice:
        try:
            return await model.choose(text, last)
        except ModelError as exc:
            if not (retry and exc.server_error):
                raise
        return await model.choose(text, last)

    def _came_late(self, call: asyncio.Task[Choice]) -> None:
        """The choice itself is thrown away."""
        if not call.cancelled() and call.exception() is None:
            self.down = False

    async def aclose(self) -> None:
        if self._late is not None:
            self._late.cancel()
            with contextlib.suppress(asyncio.CancelledError, ModelError, TimeoutError):
                await self._late
