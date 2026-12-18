"""Cut microphone audio into phrases and mark which ones were push-to-talk.

Two kinds of phrase:

* **Push-to-talk:** runs from key press to key release. ``push_to_talk`` is
  true by construction: the capture code saw the key held for every block.
  This is the only kind that can approve a write.
* **Open mic:** cut by the Step 04a energy VAD. Anyone in the room, a TV, or
  Pedro's own voice can produce one. It can make a request, never approve one.

While Pedro is speaking, open-mic audio is dropped (half duplex), so the
read-back "...say yes..." never reaches speech-to-text. Push-to-talk audio is
kept, and the loop stops playback when the key goes down (barge-in).

Audio lives only in memory, one phrase at a time; nothing is written to disk.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pedro_bridge.vad import SAMPLE_RATE, EnergyVad, Pcm, PushToTalk, VadConfig

GAP_TOLERANCE_S = 0.25
"""A block this far from where the previous one ended means audio was lost (a dropped
block, a stalled device). The VAD counts samples, so it restarts on the new time."""


@dataclass(frozen=True, slots=True)
class Phrase:
    pcm: Pcm = field(repr=False)
    started_s: float
    ended_s: float
    push_to_talk: bool


class Segmenter:
    def __init__(
        self,
        vad: VadConfig,
        *,
        min_push_to_talk_s: float = 0.2,
        max_push_to_talk_s: float = 15.0,
    ) -> None:
        self._vad_config = vad
        self._ptt = PushToTalk(min_push_to_talk_s, max_push_to_talk_s)
        self._vad: EnergyVad | None = None
        self._vad_origin = 0.0
        self._vad_next = 0.0

    @property
    def busy(self) -> bool:
        """The owner is talking: Pedro waits for this to clear before speaking a result."""
        return self._ptt.active or (self._vad is not None and self._vad.in_phrase)

    def feed(self, pcm: Pcm, *, at_s: float, ptt: bool, muted: bool) -> list[Phrase]:
        """One block of 24 kHz mono PCM whose first sample was captured at ``at_s``."""
        if ptt:
            if not self._ptt.active:
                self._vad = None  # an open-mic phrase in progress is discarded, not merged
            self._ptt.feed(pcm, at_s)
            return []
        out: list[Phrase] = []
        if self._ptt.active and (released := self._ptt.release()) is not None:
            out.append(Phrase(released[0], released[1], at_s, push_to_talk=True))
        if muted:
            self._vad = None
            return out
        if self._vad is None or abs(at_s - self._vad_next) > GAP_TOLERANCE_S:
            self._vad, self._vad_origin = EnergyVad(self._vad_config), at_s
        self._vad_next = at_s + len(pcm) / SAMPLE_RATE
        for seg in self._vad.feed(pcm):
            out.append(
                Phrase(
                    seg.pcm,
                    self._vad_origin + seg.started_ms / 1000,
                    self._vad_origin + seg.ended_ms / 1000,
                    push_to_talk=False,
                )
            )
        return out
