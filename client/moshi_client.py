"""Kyutai's Moshi client on the devices in ``voice.json``, with the mic off while there is sound.

The mic sends silence while Moshi or Pedro is talking and for a moment after, so neither
hears itself. The cost: you can't talk over them. With headphones, keep the mic open with
``PEDRO_OPEN_MIC=1``.

Run it by path with the Python environment that has ``moshi``. That environment does not
have this project's packages, so this file imports none of them. It is not in
``src/pedro_bridge`` because ``moshi.py`` there would hide Kyutai's ``moshi`` package.

    python client/moshi_client.py --voice-config voice.json --https --host localhost --port 8997

Everything but ``--voice-config`` goes to Kyutai's client.

The terminal shows what was heard, one line for each turn: You, Pedro, and Moshi when it runs.
What you and Pedro say can have email in it, so it is shown only in a terminal and never written
to a file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import moshi.client as client
import numpy as np
import sounddevice as sd

LOUD = 0.01
"""A sound level (RMS, full scale 1.0) that counts as talking."""
HOLD_S = 0.5
"""The mic stays off this long after the sound stops."""
KEY_HOLD_S = 0.1
"""This long when the owner holds the talk key to answer. Not 0: Pedro has just said "say yes"."""

# The bridge's own message (``pedro_bridge.moshi``): this kind byte, then the state.
PEDRO_STATE = 0x50
NORMAL, SPEAKING, MUTED, LISTENING = 0, 1, 2, 3
# And this one: a line for the terminal. Then who, 1 if it belongs to the line before, the text.
PEDRO_LINE = 0x51
NAMES = ("You", "Moshi", "Pedro")
LAG_S = 10.0
"""At most one word about lag in this time."""


class Conversation:
    """In place of Kyutai's two printers."""

    def __init__(self, stream: Any = None) -> None:
        self._out = stream or sys.stdout
        self._last: int | None = None
        self._lag_at = -LAG_S

    def line(self, who: int, text: str, *, more: bool) -> None:
        if who >= len(NAMES):
            return
        text = "".join(c if c.isprintable() else " " for c in text)
        start = " " if more and who == self._last else f"\n{NAMES[who]}: "
        self._last = who
        self._write(start + text)

    def _write(self, text: str) -> None:
        if not self._out.isatty():
            return  # the conversation is only shown, never saved in a file
        self._out.write(text)
        self._out.flush()

    def print_header(self) -> None: ...

    def print_pending(self) -> None: ...

    def print_token(self, token: str) -> None:
        """Only from Moshi's own server: the bridge sends lines."""
        self._write(token)

    def print_lag(self) -> None:
        if time.monotonic() - self._lag_at >= LAG_S:
            self._lag_at = time.monotonic()
            self.log("warning", "the sound lags")

    def log(self, level: str, msg: str) -> None:
        self._last = None
        print(f"\n{level}: {msg}", end="", file=sys.stderr, flush=True)


class _Socket:
    """The WebSocket without the bridge's own messages, which go to ``connection``."""

    def __init__(self, inner: Any, connection: PedroConnection) -> None:
        self._inner = inner
        self._connection = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aiter__(self) -> AsyncIterator[Any]:
        async for message in self._inner:
            data = message.data
            if isinstance(data, bytes) and len(data) == 2 and data[0] == PEDRO_STATE:
                self._connection.told(data[1])
            elif isinstance(data, bytes) and len(data) > 3 and data[0] == PEDRO_LINE:
                text = data[3:].decode(errors="replace")
                self._connection.conversation.line(data[1], text, more=data[2] == 1)
            else:
                yield message


class PedroConnection(client.Connection):  # type: ignore[misc]
    open_mic = False

    def __init__(self, printer: Any, websocket: Any, *args: Any, **kwargs: Any) -> None:
        self.state = NORMAL
        self.conversation = printer
        self._off_until = 0.0
        super().__init__(printer, _Socket(websocket, self), *args, **kwargs)

    def told(self, state: int) -> None:
        self.state = state
        if state == LISTENING:
            self._off_until = min(self._off_until, time.monotonic() + KEY_HOLD_S)

    def _on_audio_output(self, out_data: Any, frames: int, time_: Any, status: Any) -> None:
        state, nothing = self.state, self._output_queue.empty()
        if nothing and state != NORMAL:
            out_data.fill(0)  # the bridge is holding Moshi back: not a lag to report
        else:
            super()._on_audio_output(out_data, frames, time_, status)
        loud = float(np.sqrt(np.mean(np.square(out_data)))) > LOUD
        # Moshi streams all the time, even when quiet. Nothing at all, without word from the
        # bridge, means that it lags: the sound will be back any moment.
        if loud or state == SPEAKING or (nothing and state == NORMAL):
            self._off_until = time.monotonic() + HOLD_S

    def _on_audio_input(self, in_data: Any, frames: int, time_: Any, status: Any) -> None:
        if not self.open_mic and time.monotonic() < self._off_until:
            in_data = np.zeros_like(in_data)
        super()._on_audio_input(in_data, frames, time_, status)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, add_help=False, allow_abbrev=False)
    parser.add_argument("--voice-config", type=Path, required=True)
    args, rest = parser.parse_known_args(argv)
    voice = json.loads(args.voice_config.read_text())
    try:
        mic = sd.query_devices(voice.get("input_device"), "input")
        out = sd.query_devices(voice.get("output_device"), "output")
    except ValueError as exc:
        sys.exit(f"audio device not found: {exc}\nIs it plugged in? See {args.voice_config}")
    sd.default.device = (mic["index"], out["index"])
    PedroConnection.open_mic = os.environ.get("PEDRO_OPEN_MIC") == "1"
    client.Connection = PedroConnection
    client.Printer = client.RawPrinter = Conversation
    print(f"mic: {mic['name']}   sound: {out['name']}", file=sys.stderr, flush=True)
    how = (
        "stays on all the time" if PedroConnection.open_mic else "is off while Moshi or Pedro talks"
    )
    print(f"mic {how}", file=sys.stderr, flush=True)
    sys.argv[1:] = rest
    client.main()


if __name__ == "__main__":
    main()
