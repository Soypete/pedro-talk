# LFM3 does not make sentences out of noise, but "Thank you." out of clicks

192 synthetic clips of 0.3 to 0.8 s at three levels, and 24 real short phrases, at commit `ff57cba`.
Each clip was used once, with LFM3 at temperature 0. There are no real breaths or rooms in it.

- 113 of the 144 breaths, noises, hums and clicks were long and loud enough to be sent to LFM3. It almost always
  returned something, mostly one word or syllable ("Oh.", "Okay.", "F."). No clip became a question.
- The only result with two words was "Thank you.", for 6 of the 9 rows of clicks that were sent.
- The end of a cut sentence gives two words or more in 28 of 46, nearly always words that were in it.
- A real "How are you?" took 0.54 s with one voice and 0.74 s with the other. A phrase of 0.6 s is long
  enough to have been said.

A check from the sound that would stop the clicks: at least 100 ms of sound without a break. The
clicks had 40 ms, and the shortest real phrase had 300 ms. It is not built. It would not stop breaths, hums or room noise (200 ms
and more), and length and level do not separate those from speech either. Their single words are left
to the choice between an answer and silence.
