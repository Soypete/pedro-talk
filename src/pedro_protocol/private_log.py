"""Process logs without conversation text.

A traceback ends with the error's message, and that can quote what was being handled: the
owner's words, a model's reply, an email. So a log line has the error's type and where it
happened, and the message only when ``debug.conversation_log`` is on (``log_text``).
"""

from __future__ import annotations

import logging
import sys
import threading
import traceback
from types import TracebackType
from typing import Any, TextIO

FORMAT = "%(levelname)s %(message)s"


class _WithoutText(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if record.name == "asyncio" and record.exc_info:
            # Its message goes on with the task's ``repr``, which has the error's message.
            record = logging.makeLogRecord(record.__dict__)
            record.msg, record.args = record.getMessage().partition("\n")[0], ()
        return super().format(record)

    def formatException(self, ei: Any) -> str:
        return "\n".join(_chain(ei[1]))


def _chain(exc: BaseException | None) -> list[str]:
    """The error and what caused it, the cause first as in a traceback."""
    parts: list[str] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        frames = "".join(traceback.format_tb(exc.__traceback__))
        parts.append(f"{frames}{type(exc).__name__} (its text is only logged in debug)")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return parts[::-1]


def start_logging(stream: TextIO | None = None) -> None:
    """Log to stderr, also the errors that nothing caught."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(_WithoutText(FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    sys.excepthook = _uncaught
    threading.excepthook = lambda args: _uncaught(
        args.exc_type, args.exc_value or args.exc_type(), args.exc_traceback
    )


def log_text() -> None:
    """Debugging: whole tracebacks from now on."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler.formatter, _WithoutText):
            handler.setFormatter(logging.Formatter(FORMAT))


def _uncaught(kind: type[BaseException], exc: BaseException, trace: TracebackType | None) -> None:
    if issubclass(kind, KeyboardInterrupt):
        return
    logging.getLogger("pedro").critical("stopped by an error", exc_info=(kind, exc, trace))
