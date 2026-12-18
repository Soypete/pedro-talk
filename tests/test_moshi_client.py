"""``client/moshi_client.py`` on fakes of Kyutai's client and PortAudio."""

from __future__ import annotations

import importlib.util
import json
import queue
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest

from pedro_bridge.moshi import PEDRO_STATE, MoshiKind, PedroState, kind_of, pedro_state

SCRIPT = Path(__file__).resolve().parent.parent / "client" / "moshi_client.py"
FRAME = 1920


class StockConnection:
    """What the wrapper uses of ``moshi.client.Connection``, as in Kyutai's source."""

    def __init__(self, printer: Any, websocket: Any, **_: Any) -> None:
        self.websocket = websocket
        self._output_queue: queue.Queue[Any] = queue.Queue()
        self.sent: list[float] = []
        self.kinds: list[int] = []
        self.lags = 0

    async def _recv_loop(self) -> None:
        async for message in self.websocket:
            self.kinds.append(message.data[0])

    def _on_audio_input(self, in_data: Any, frames: int, time_: Any, status: Any) -> None:
        self.sent.append(float(np.max(np.abs(in_data))))

    def _on_audio_output(self, out_data: Any, frames: int, time_: Any, status: Any) -> None:
        try:
            out_data[:, 0] = self._output_queue.get(block=False)
        except queue.Empty:
            out_data.fill(0)
            self.lags += 1


class Socket:
    def __init__(self, *messages: bytes) -> None:
        self.messages = messages
        self.sent: list[bytes] = []

    async def __aiter__(self) -> AsyncIterator[Any]:
        for data in self.messages:
            yield SimpleNamespace(data=data)

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)


class Rig:
    def __init__(self, module: Any, monkeypatch: pytest.MonkeyPatch, *, open_mic: bool) -> None:
        self.now = 100.0
        monkeypatch.setattr(module.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(module.PedroConnection, "open_mic", open_mic)
        self.module = module
        self.conn = module.PedroConnection(None, Socket())

    async def tell(self, state: PedroState) -> None:
        self.conn.websocket._inner = Socket(pedro_state(state))
        await self.conn._recv_loop()

    def play(self, level: float | None) -> None:
        """One 80 ms output block. ``None``: nothing has arrived."""
        if level is not None:
            self.conn._output_queue.put(np.full(FRAME, level, np.float32))
        self.conn._on_audio_output(np.zeros((FRAME, 1), np.float32), FRAME, None, None)
        self.now += 0.08

    def mic_on(self) -> bool:
        self.conn._on_audio_input(np.full((FRAME, 1), 0.3, np.float32), FRAME, None, None)
        return bool(self.conn.sent[-1] > 0)


@pytest.fixture
def module(monkeypatch: pytest.MonkeyPatch) -> Any:
    stock = ModuleType("moshi.client")
    stock.Connection = StockConnection  # type: ignore[attr-defined]
    stock.main = lambda: None  # type: ignore[attr-defined]
    package = ModuleType("moshi")
    package.client = stock  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "moshi", package)
    monkeypatch.setitem(sys.modules, "moshi.client", stock)
    monkeypatch.setitem(sys.modules, "sounddevice", ModuleType("sounddevice"))
    spec = importlib.util.spec_from_file_location("moshi_client", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def test_both_sides_agree_on_the_message(module: Any) -> None:
    """The client runs in Moshi's own Python environment, so it cannot import the bridge."""
    assert module.PEDRO_STATE == PEDRO_STATE
    assert tuple(PedroState) == (
        module.NORMAL,
        module.SPEAKING,
        module.MUTED,
        module.LISTENING,
    )
    assert kind_of(pedro_state(PedroState.MUTED)) is None  # not one of Moshi's own kinds
    assert PEDRO_STATE not in list(MoshiKind)


def test_the_mic_is_off_while_moshi_is_loud_and_half_a_second_after(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(module, monkeypatch, open_mic=False)
    rig.play(0.0)
    assert rig.mic_on()
    rig.play(0.2)
    assert not rig.mic_on()
    for _ in range(4):
        rig.play(0.0)
    assert not rig.mic_on()
    for _ in range(3):
        rig.play(0.0)
    assert rig.mic_on()


async def test_the_mic_is_off_while_pedro_speaks_and_on_while_moshi_is_muted(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(module, monkeypatch, open_mic=False)
    await rig.tell(PedroState.SPEAKING)
    for _ in range(20):
        rig.play(None)
        assert not rig.mic_on()
    await rig.tell(PedroState.MUTED)
    for _ in range(7):  # the half second after Pedro
        rig.play(None)
    for _ in range(190):  # 15 s with nothing arriving
        rig.play(None)
        assert rig.mic_on()
    assert rig.conn.lags == 0  # silence on purpose is not reported as lag


async def test_the_mic_is_on_soon_after_pedro_when_the_owner_holds_the_key(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(module, monkeypatch, open_mic=False)
    await rig.tell(PedroState.SPEAKING)
    rig.play(None)
    await rig.tell(PedroState.LISTENING)
    assert not rig.mic_on()  # the last of Pedro's "say yes" is still in the room
    rig.play(None)
    rig.play(None)
    assert rig.mic_on()


async def test_without_word_from_the_bridge_missing_sound_turns_the_mic_off(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(module, monkeypatch, open_mic=False)
    rig.play(None)
    assert not rig.mic_on()
    assert rig.conn.lags == 1


async def test_an_open_mic_is_never_turned_off(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(module, monkeypatch, open_mic=True)
    await rig.tell(PedroState.SPEAKING)
    for level in (None, 0.5, 0.0):
        rig.play(level)
        assert rig.mic_on()


async def test_only_the_bridges_message_is_kept_from_the_stock_client(module: Any) -> None:
    socket = Socket(b"\x00", pedro_state(PedroState.MUTED), b"\x01ogg", b"\x02hi")
    conn = module.PedroConnection(None, socket)
    await conn._recv_loop()
    assert conn.kinds == [0, 1, 2]
    await conn.websocket.send_bytes(b"\x01mic")
    assert socket.sent == [b"\x01mic"]


@pytest.mark.parametrize("open_mic", [False, True])
def test_main_uses_the_devices_in_voice_json(
    module: Any, monkeypatch: pytest.MonkeyPatch, root: Path, open_mic: bool
) -> None:
    ran: list[list[str]] = []
    found = {("Desk Mic", "input"): 3, ("Desk Speakers", "output"): 5}

    def query_devices(name: str, kind: str) -> dict[str, object]:
        if (name, kind) not in found:
            raise ValueError(f"No {kind} device matching {name!r}")
        return {"name": name, "index": found[name, kind]}

    sd = SimpleNamespace(query_devices=query_devices, default=SimpleNamespace(device=None))
    monkeypatch.setattr(module, "sd", sd)
    monkeypatch.setattr(module.client, "main", lambda: ran.append(sys.argv[1:]))
    monkeypatch.setattr(sys, "argv", ["moshi_client.py"])
    monkeypatch.setenv("PEDRO_OPEN_MIC", "1" if open_mic else "0")
    voice = root / "voice.json"
    voice.write_text(json.dumps({"input_device": "Desk Mic", "output_device": "Desk Speakers"}))
    module.main(["--voice-config", str(voice), "--https", "--port", "8997"])
    assert sd.default.device == (3, 5)
    assert ran == [["--https", "--port", "8997"]]
    assert module.client.Connection is module.PedroConnection
    assert module.PedroConnection.open_mic is open_mic
    voice.write_text(json.dumps({"input_device": "Gone"}))
    with pytest.raises(SystemExit, match="Gone"):
        module.main(["--voice-config", str(voice)])
