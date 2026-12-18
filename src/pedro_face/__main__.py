"""Play a synthetic fixture in a small local window."""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from .feed import Receiver
from .fixture import Frame, frame_at, load_fixture

# Paths are fixed names under an explicitly configured owner directory.
ART = {
    "idle": "Happy",
    "listening": "Happy",
    "talking": "Happy",
    "confused": "Confused",
    "broken": "Broken",
}


def shown(frame: Frame, before: Frame) -> Frame:
    """Checking changes nothing that can be seen: the face keeps what it showed ``before``.
    Only a mouth that was talking closes."""
    if frame.state != "checking":
        return frame
    return Frame(0, "idle" if before.state == "talking" else before.state, 0.0)


def load_art(directory: Path | None, photo_image: Any) -> dict[str, Any]:
    """Load and shrink each configured image once; invalid assets use the placeholder."""
    if directory is None:
        return {}
    images: dict[str, Any] = {}
    for expression in set(ART.values()):
        for name in (f"PedroBot_{expression}.png", f"PedroBot_4K_{expression}.png"):
            try:
                image = photo_image(file=str(directory / name))
                factor = max(1, math.ceil(max(image.width(), image.height()) / 220))
                images[expression] = image.subsample(factor, factor)
                break
            except Exception:  # noqa: S112 - missing or invalid image falls back
                continue
    return images


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path)
    mode.add_argument("--socket", type=Path, help="new socket in an owner-only 0700 directory")
    parser.add_argument(
        "--asset-dir",
        type=Path,
        default=os.environ.get("PEDRO_FACE_ASSET_DIR"),
        help="owner's local Pedro PNG directory (or PEDRO_FACE_ASSET_DIR)",
    )
    args = parser.parse_args()
    try:
        frames = load_fixture(args.fixture) if args.fixture else ()
        import tkinter as tk

        root = tk.Tk()
        try:
            receiver = Receiver(args.socket) if args.socket else None
        except (OSError, ValueError):
            root.destroy()
            raise
    except (OSError, ValueError, ImportError, RuntimeError) as exc:
        print(f"pedro-face: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Tk raises TclError when no display is available.
        print(f"pedro-face: cannot open window ({type(exc).__name__})", file=sys.stderr)
        return 1

    root.title("Pedro")
    canvas = tk.Canvas(root, width=280, height=300, bg="#f5eee3", highlightthickness=0)
    canvas.pack()
    images = load_art(Path(args.asset_dir) if args.asset_dir else None, tk.PhotoImage)
    start = time.monotonic()
    last = Frame(0, "idle", 0.0)

    def draw() -> None:
        nonlocal last
        if receiver:
            state, level = receiver.poll()
            frame = Frame(0, state, level)
        else:
            frame = frame_at(frames, int((time.monotonic() - start) * 1000))
        last = frame = shown(frame, last)
        canvas.delete("all")
        art = images.get(ART[frame.state])
        if art is not None:
            bob = round(frame.level * 9) if frame.state == "talking" else 0
            canvas.create_image(140, 130 - bob, image=art)
        else:
            draw_placeholder(frame)
        canvas.create_text(
            140, 263, text=frame.state.capitalize(), fill="#402f35", font=("Helvetica", 16, "bold")
        )
        root.after(50, draw)

    def draw_placeholder(frame: Frame) -> None:
        canvas.create_oval(38, 25, 242, 229, fill="#efb963", outline="#402f35", width=5)
        canvas.create_oval(78, 91, 98, 113, fill="#402f35", outline="")
        canvas.create_oval(182, 91, 202, 113, fill="#402f35", outline="")
        if frame.state == "talking":
            radius = 4 + 22 * frame.level
            canvas.create_oval(121, 165 - radius, 159, 165 + radius, fill="#57333a", outline="")
        else:
            canvas.create_arc(
                105, 137, 175, 181, start=200, extent=140, style="arc", outline="#57333a", width=4
            )
        if frame.state == "listening":
            canvas.create_arc(22, 75, 60, 145, start=90, extent=180, style="arc", width=3)

    draw()
    try:
        root.mainloop()
    finally:
        if receiver:
            receiver.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
