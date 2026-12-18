import json
from pathlib import Path

import pytest

from pedro_face.fixture import frame_at, load_fixture

FIXTURE = Path(__file__).resolve().parents[1] / "src/pedro_face/demo.json"


def test_demo_transitions_and_loops() -> None:
    frames = load_fixture(FIXTURE)
    assert [frame_at(frames, t).state for t in (0, 1800, 3600, 5400, 6200, 7500, 8500)] == [
        "idle",
        "listening",
        "checking",
        "talking",
        "checking",
        "idle",
        "idle",
    ]
    assert frame_at(frames, 5400).level > frame_at(frames, 5200).level


@pytest.mark.parametrize(
    "bad",
    [
        [{"at_ms": 0, "state": "talking", "level": 2}, {"at_ms": 1, "state": "idle", "level": 0}],
        [{"at_ms": 0, "state": "idle", "level": 0}, {"at_ms": 0, "state": "idle", "level": 0}],
        [{"at_ms": 0, "state": "idle", "level": 1}, {"at_ms": 1, "state": "idle", "level": 0}],
    ],
)
def test_invalid_fixture_fails_closed(tmp_path: Path, bad: object) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError, match=r"invalid level|frame times|level requires talking"):
        load_fixture(path)


def test_generated_png_assets_and_fallback(tmp_path: Path) -> None:
    import tkinter as tk

    from pedro_face.__main__ import ART, load_art

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    root.withdraw()
    try:
        # Generate a synthetic image without reading the owner's art.
        image = tk.PhotoImage(width=2, height=2)
        image.put("#ff0000", to=(0, 0, 2, 2))
        image.write(str(tmp_path / "PedroBot_Happy.png"), format="png")
        images = load_art(tmp_path, tk.PhotoImage)
        assert ART["talking"] == ART["listening"] == "Happy"
        assert "checking" not in ART
        assert ART["confused"] == "Confused"
        assert ART["broken"] == "Broken"
        assert "Happy" in images
        assert load_art(None, tk.PhotoImage) == {}
    finally:
        root.destroy()


def test_checking_keeps_the_image_and_does_not_bob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import SimpleNamespace
    from typing import Any

    from pedro_face import __main__ as face
    from pedro_face.fixture import Frame

    positions: list[int] = []

    class Root:
        def title(self, _title: str) -> None:
            pass

        def after(self, *_args: Any) -> None:
            pass

        def mainloop(self) -> None:
            pass

    class Canvas:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def pack(self) -> None:
            pass

        def delete(self, *_args: Any) -> None:
            pass

        def create_image(self, _x: int, y: int, **_kwargs: Any) -> None:
            positions.append(y)

        def create_text(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    monkeypatch.setitem(
        sys.modules, "tkinter", SimpleNamespace(Tk=Root, Canvas=Canvas, PhotoImage=object)
    )
    monkeypatch.setattr(face, "load_art", lambda *_args: {"Happy": object()})
    monkeypatch.setattr(sys, "argv", ["pedro_face", "--fixture", str(FIXTURE)])
    monkeypatch.setattr(face, "frame_at", lambda *_args: Frame(0, "checking", 0.8))
    assert face.main() == 0
    monkeypatch.setattr(face, "frame_at", lambda *_args: Frame(0, "talking", 0.8))
    assert face.main() == 0
    assert positions == [130, 123]


def test_checking_keeps_what_was_shown() -> None:
    from pedro_face.__main__ import shown
    from pedro_face.fixture import Frame

    checking = Frame(5, "checking", 0.0)
    for state in ("idle", "listening", "confused", "broken"):
        assert shown(checking, Frame(0, state, 0.0)).state == state
    assert shown(checking, Frame(0, "talking", 0.8)) == Frame(0, "idle", 0.0)
    talking = Frame(5, "talking", 0.4)
    assert shown(talking, Frame(0, "idle", 0.0)) is talking
