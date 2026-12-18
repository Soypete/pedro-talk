"""Speak due reminders and scheduled runs: each fire once, and never over an approval.

A ``Notification`` answers no request, so it is not matched with one, and it cannot ask
for an approval. Its text may come from an assistant. It therefore waits while a change
is read back and while its window is open, so it cannot talk over what is approved.

This needs only a way to say something and a reason to wait, so any front end can use it.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable

from pedro_protocol import Notification

from .approver import Say
from .conversation import ConversationLog, Turn

MAX_REMEMBERED = 256
"""Fires kept to recognise a repeat, oldest dropped first."""


class Notices:
    def __init__(
        self, say: Say, *, waiting: Callable[[], bool], log: ConversationLog | None = None
    ) -> None:
        self._say = say
        self._log = log or ConversationLog()
        self._waiting = waiting
        self._due: deque[tuple[Notification, bool]] = deque()
        """Each with whether it may be said once more if it does not play to the end."""
        self._seen: OrderedDict[str, None] = OrderedDict()

    def receive(self, notification: Notification) -> bool:
        """``False``: this fire was already received."""
        if notification.notification_id in self._seen:
            return False
        self._seen[notification.notification_id] = None
        if len(self._seen) > MAX_REMEMBERED:
            self._seen.popitem(last=False)
        with self._log.about(Turn(notification.correlation_id)):
            self._log.record(
                "notification",
                notification_id=notification.notification_id,
                notification_kind=notification.kind.value,
                text=notification.text,
            )
        self._due.append((notification, True))
        self.release()
        return True

    def release(self) -> None:
        """Say what is due, unless an approval is going on. Call it on every tick."""
        while self._due and not self._waiting():
            self._start(*self._due.popleft())

    def _start(self, notification: Notification, again: bool) -> None:
        def played(ok: bool) -> None:
            if not ok and again:  # interrupted or failed
                self._due.append((notification, False))

        with self._log.about(Turn(notification.correlation_id)):
            self._say(notification.text, on_played=played)
