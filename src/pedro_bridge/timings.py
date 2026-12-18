"""Every timing of the handoff between Moshi and Pedro's answers, in one place.

Tune them here after a live test. The conversation log shows what they do: when a phrase
ended, when Moshi was held or muted, and when the answer's sound started. The time limits
for the model are the worker's: ``decision_s`` and ``decision_down_s`` in its ``routing``.
"""

from __future__ import annotations

# The owner's phrase --------------------------------------------------------------------------

PHRASE_QUIET_MS = 700
"""This much quiet ends a phrase. Shorter answers sooner, and cuts off a slow speaker."""

TALKING_MS = 200
"""Voice of this length is the owner talking, and Moshi is held. Less is a click or a cough."""

TAP_MS = 300
"""The talk key must be down this long. A shorter tap changes nothing: whoever types with the space
bar as the talk key neither starts nor cuts a phrase."""

# Holding Moshi until the decision -------------------------------------------------------------

HEAR_S = 3.0
"""The longest wait for a transcript."""

DECISION_GRACE_S = 1.0
"""After the worker's own limit for the decision, before the bridge gives up on the worker."""

MIC_LOST_S = 1.0
"""Without any sound from the microphone for this long, the owner is not talking any more."""

# Moshi's sound --------------------------------------------------------------------------------

LOUD = 0.01
"""A sound level (RMS, full scale 1.0) that counts as Moshi talking."""

PAUSE_KEPT_S = 0.24
"""Moshi catches up after a hold by shortening its pauses, but never below this."""

RESUME_PAUSE_S = 0.24
"""After a mute, or when the owner talked over it, Moshi comes back at a pause of this length
in its own speech ..."""

RESUME_WAIT_S = 3.0
"""... or after this long, when it does not pause."""

# After Pedro has answered ---------------------------------------------------------------------

QUIET_AFTER_ANSWER_S = 15.0
"""Without a new phrase, Moshi may talk again after this long. A phrase that starts in time may
finish, so the most is twice this."""

# Telling Moshi an answer privately ------------------------------------------------------------

RELAY_WAIT_S = 2.5
"""Moshi must start to pass the answer on this soon after the message. Otherwise Pedro says it
aloud."""

# When the model is down -----------------------------------------------------------------------

OUTAGE_REPEAT_S = 300.0
"""The line about it is said once, and again when it is still down after this long."""
