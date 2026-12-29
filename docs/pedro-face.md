# Pedro face: live owner runbook and fixture

The Tk window displays the owner's own PNGs from a configured directory; with
no assets it draws a placeholder. No art is copied into this repository. Idle,
listening and talking use Happy. While Pedro checks something the face stays as it is:
no other image, effect or label. Fixture states
`confused` and `broken` use Confused and Broken. Live error/refusal expression
signals are not yet wired. Talking bobs with the audio level. The smaller
`PedroBot_<expression>.png` is preferred; 4K is the fallback. Missing or
unreadable images use the placeholder.

LFM3 is the default; Moshi is an optional separate front end. The face is
purely decorative: a bounded queue drops events when full, and a daemon thread
analyzes audio and sends scalar state/level datagrams to a 0600 socket in an
owner-owned 0700 directory. The socket contains no audio or text. LFM3 listening
comes from push-to-talk/VAD, checking from in-flight work, and talking from
speaker playback with 50 ms WAV levels. Moshi forwarding happens first; a
bounded copy of upstream Ogg/Opus is decoded off-path for output level. Talking
wins over listening, then idle, and checking is received but not shown; stale events expire after one
second. A slow, absent or crashed face drops events without waiting. In Moshi
result-voice mode, checking follows pending worker requests and talking follows
result playback; Moshi listening is not shown. Moshi silence detection is
an estimate, and dropped encoded chunks can disrupt decoding for that session.
The live path is not yet tested with a real microphone or the running servers.

## Live run: LFM3

Use separate terminals, each starting in the checkout. Install the
project and optional live audio dependencies first (`uv sync --extra live`), and
give the terminal macOS Microphone and Input Monitoring permissions. These
commands use a model server named `pedrogpt` with `qwen3.8-27b` loaded; put in
your own server's address.

1. Start LFM3 speech-to-text (requires the model available to llama; `-hf` may
   download it if it is not cached):

   ```sh
   llama serve -hf LiquidAI/LFM3-Audio-2B-GGUF:Q4_K_M --temp 0 \
     --host 127.0.0.1 --port 9931 --alias lfm3-audio-2b -c 8192
   ```

2. Prepare private local configs. The paths below select the cached TTS GGUF
   and its matching mmproj; verify the files exist. The worker `base_url` is the
   server root: the code itself appends `/v1/chat/completions`, so putting
   `/v1` in the config would be rejected. `thinking: false` already sends
   `chat_template_kwargs.enable_thinking=false`.

   ```sh
   export PEDRO_TTS_MODEL="$(ls "$HOME"/.cache/huggingface/hub/models--LiquidAI--LFM3-Audio-2B-GGUF/snapshots/*/LFM3-Audio-2B-Q4_K_M.gguf | head -n 1)"
   export PEDRO_TTS_MMPROJ="$(dirname "$PEDRO_TTS_MODEL")/mmproj-LFM3-Audio-2B-Q8_0.gguf"
   mkdir -p "$HOME/.pedro-realtime/face"
   chmod 700 "$HOME/.pedro-realtime/face"
   python3 - <<'PY'
   import json, os
   from pathlib import Path
   dest = Path.home() / '.pedro-realtime/face'
   worker = json.loads(Path('config.pedrogpt.example.json').read_text())
   worker.update(utterance_socket=str(dest / 'bridge.sock'),
                 result_socket=str(dest / 'results.sock'),
                 state_db=str(dest / 'state.sqlite3'), audit_log=str(dest / 'audit.jsonl'))
   worker['model'].update(base_url='http://pedrogpt:8000', model='qwen3.8-27b',
                          allow_remote=True, thinking=False)
   voice = json.loads(Path('config.voice.pedrogpt.example.json').read_text())
   voice['worker_config'] = str(dest / 'worker.json')
   voice['stt']['url'] = 'http://127.0.0.1:9931'
   voice['tts']['model'] = os.environ['PEDRO_TTS_MODEL']
   voice['tts']['mmproj'] = os.environ['PEDRO_TTS_MMPROJ']
   for name, data in [('worker.json', worker), ('voice.json', voice)]:
       path = dest / name
       path.write_text(json.dumps(data, indent=2))
       path.chmod(0o600)
   PY
   ```

3. Start the worker (its brain is the owner's tailnet service). Kei is unset in
   this example, so Kei-protected operations fail closed. Hand-offs to agents
   do not ask Kei; each is read back and sent only after a push-to-talk yes:

   ```sh
   uv run pedro-worker --config "$HOME/.pedro-realtime/face/worker.json"
   ```

4. Start the voice loop, enabling the best-effort face publisher. It may start
   before the face window; events are dropped until the window exists:

   ```sh
   PEDRO_FACE_SOCKET="$HOME/.pedro-realtime/face/face.sock" \
     uv run pedro-voice --config "$HOME/.pedro-realtime/face/voice.json"
   ```

5. Open the face in another terminal, then talk using the microphone or hold
   right Option (`alt_r`) for push-to-talk:

   ```sh
   PEDRO_FACE_ASSET_DIR="$HOME/Pictures/pedro-face" \
     uv run python -m pedro_face --socket "$HOME/.pedro-realtime/face/face.sock"
   ```

   The socket must not already exist. Closing the window normally removes it;
   after a crash, verify no face is running before removing the stale socket.
   The face never changes approval logic. If the brain is down, a request can
   still get a waiting phrase (“One sec.”) and then report the model failure or give-up; it cannot
   produce a successful brain-backed result. If the first answer takes more than
   about five seconds, pedrogpt may be reloading another model (one resident at a
   time); check `http://pedrogpt:8000/v1/models` for `qwen3.8-27b`. This is an
   owner-reported operational hint, not a diagnosis verified here.

## Moshi result voice

The config preparation above uses its own sockets, state and audit under
`~/.pedro-realtime/face`, so it does not touch another worker that runs on
`~/.pedro-realtime/run`. Moshi must already
be running at `wss://localhost:8998`, and port 8997 must be free. Do not
run the LFM3 voice loop simultaneously: it would contend for these new sockets.
Use separate terminals from the checkout:

1. Start LFM3 STT on 9931 and prepare the private configs as in steps 1–2 above.
2. Start the worker with the config prepared above:

   ```sh
   uv run pedro-worker --config "$HOME/.pedro-realtime/face/worker.json"
   ```

3. Start the face window:

   ```sh
   PEDRO_FACE_ASSET_DIR="$HOME/Pictures/pedro-face" \
     uv run python -m pedro_face --socket "$HOME/.pedro-realtime/face/face.sock"
   ```

4. Start the bridge and result voice in one process (one Moshi session at a time):

   ```sh
   C="$HOME/.pedro-realtime/moshi/certs"
   PEDRO_FACE_SOCKET="$HOME/.pedro-realtime/face/face.sock" uv run pedro-bridge \
     --listen-host 127.0.0.1 --listen-port 8997 \
     --upstream wss://localhost:8998 --upstream-ca "$C/cert.pem" \
     --tls-cert "$C/cert.pem" --tls-key "$C/key.pem" \
     --socket "$HOME/.pedro-realtime/face/bridge.sock" \
     --stt lfm --stt-url http://127.0.0.1:9931 \
     --voice-config "$HOME/.pedro-realtime/face/voice.json"
   ```

5. In the owner's Moshi Python environment, connect the client:

   ```sh
   SSL_CERT_FILE="$HOME/.pedro-realtime/moshi/certs/cert.pem" \
     python client/moshi_client.py --voice-config "$HOME/.pedro-realtime/face/voice.json" \
     --https --host localhost --port 8997
   ```

   `client/moshi_client.py` is Kyutai's client with three additions. It uses the devices in
   `voice.json`. It turns the mic off while Moshi or Pedro talks and for 0.5 s after; with
   headphones, set `PEDRO_OPEN_MIC=1` to keep the mic on. And it shows the conversation as it is
   heard, see below. Kyutai's own client (`python -m moshi.client`) also works for the sound, but
   it shows no text with the result voice, and logs a warning for each of the bridge's messages.

**What the terminal shows**: one line for each turn, labelled You, Pedro or Moshi, in the order in
which they were heard. "You" is what LFM3 understood, also when that was the TV. A word of Moshi's
that was muted, or held and dropped, is not shown; it is only in the conversation log, when that is on. The lines can have
email in them. They are display, not a log: the client shows them only in a terminal, never in a
redirected file (`tee` and `>` get none), and the bridge sends none to a web page: a browser's
upgrade, which always carries an `Origin` header, is refused outright, and the shown lines are
held back from any client that sent one even so.
To hide them, set `"show_conversation": false` in the worker config.

### One voice: without Moshi

`"routing": {"send_or_drop": true, "one_voice": true}` in `worker.json`, off by default;
`config.one-voice.pedrogpt.example.json` and `config.one-voice-pi.pedrogpt.example.json` have it on.
Pedro is then the only voice. The steps above stay the same, with these differences:

- Moshi's server is not used and does not have to run. `--upstream` and `--upstream-ca` can be left
  out. `--answers through-moshi` is refused. The client still runs in Moshi's Python environment.
- Pedro also answers small talk, in one or two short sentences. What is not for Pedro gets silence:
  noise, half sentences, other people, the TV. The model decides, and when it is not sure, it is
  silent ([tool-loop.md](tool-loop.md#one-voice)).
- Pedro answers the last thing you said. What you say before Pedro has begun to speak belongs
  together and gets one answer. An older answer to small talk or a question is then not played, and
  Pedro does not remember it as said. A request (email, calendar, a reminder) is not joined with
  others and always gets its own answer. Pi's answer waits up to 12 s for the reply to something newer.
- While Pi reads your email you can go on talking. Pedro answers and does not guess what is in it.
- When the model or the worker is down, Pedro says "Oh, looks like our agent is down." and nothing
  more. It is said again if it is still down after 5 minutes.
- There is no greeting at the start, and no session limit of 360 s, which was Moshi's.

The mic, the talk key, Kei, the speech checks and the log work as with Moshi. The rest of this
section is about Moshi's sound.

**Moshi waits for the decision.** With `routing.send_or_drop`, the bridge holds Moshi's sound
from the moment you talk until the model has decided who answers, with the mic on. If Moshi
answers, its reply is played from the beginning, a little late. Skipping the held part would
start a greeting in the middle of a word. Later pauses are shortened until Moshi is on time
again. If Moshi was in the middle of something when you spoke, it comes back at its next
pause, and not in the middle of the sentence. It fades in and out, so there is no click.

**When the model or the worker is down**, Pedro says once "Oh, looks like our agent is down. I can
only chat for now.", and Moshi chats on. It is said again if it is still down after 5 minutes. The
line is made at startup. What you asked for in that time is not done later, and Moshi can still
promise things, because it doesn't know. No limit can leave Moshi muted for good: the clock alone
ends each one. All of them are in `src/pedro_bridge/timings.py`.

**Moshi is quiet as soon as Pedro takes a request.** Moshi hears each request too, and would make
up its own answer. With `routing.send_or_drop`, the worker tells the bridge when it takes a
request, and Moshi is muted from then on, with the mic on. There is no filler, except for email
through Pi (below): it is quiet until the answer comes. The mute ends with the answer. If the answer is empty, fails, takes longer than
`reply_budget_s` plus 20 s, or the worker goes away, Pedro says one short line and Moshi comes
back. If nothing can be spoken at all, Moshi comes back too. A request made during the wait
is answered after the first one, and a due reminder waits for the answer.

**While Pi reads your email**, which takes 10 to 20 s or more, Pedro says one line in his own voice:
"Let me look at your email." The worker tells the bridge when Pi has really begun, so you don't hear
it when Pi is busy or not ready, or for anything else. It is said once. It is skipped when you say
more, or when the answer is already there. The line is made at startup, and without it
everything else works the same. It is not the answer: Moshi stays quiet about the email, and you can
still make small talk with it. In the conversation log it is a `fixed` line with its own times.

**A long answer starts sooner.** Pedro says the first sentence while the rest is being made. Moshi
stays quiet in between. Read-backs, reminders and fixed lines are made in one piece.

**Who says an answer** is a setting of the bridge: `--answers aloud` (the default) or
`--answers through-moshi`. With the second, LFM3 says the answer to Moshi alone, in place of the
microphone ("... Can you say that again?"), and you hear only what Moshi says then. If Moshi
does not start within 2.5 s, Pedro says the answer aloud. Moshi may also change it, and no check
catches that: [evals/handoff](../evals/handoff/README.md) measures how often. Only answers in
Qwen's own words go this way. Read-backs, what was done after a yes, reminders, refusals, and
everything from mail, calendar, tools or agents stays in Pedro's voice, word for word. A private
message is in the conversation log as "pedro to moshi". It is never transcribed, so it can't
become a request or a yes.

**Moshi stays muted after Pedro answers.** Once Pedro has spoken a result, refusal, read-back
or hand-off notice, Moshi is muted until you have said something new, or for 15 s (30 s at most, so that a phrase can
finish). Its sound returns when your phrase ends, not when it starts: otherwise the client
would hear Moshi and turn your mic off. A read-back keeps it muted until the approval is
over. Small talk never mutes it. The bridge tells the client with its own message, kind byte
`0x50` and a state: 0 normal, 1 Pedro is speaking (mic off), 2 Moshi is muted (mic on), 3 the
same while you hold the talk key to answer a read-back (mic on 0.1 s after Pedro's sound, not 0.5 s). A line for
the terminal has the kind byte `0x51`.

Moshi is already talking, so the bridge says
nothing while the worker thinks: no “Let me see.”. At a detected pause it speaks only the
correlated worker results Moshi cannot know: tool results, read-backs, refusals, and a
hand-off's started and finished notices. A `no_action` result (small talk, stray sounds)
is never spoken, not even “I didn't find anything to do for that.”. Without
`routing.send_or_drop`, a transcript whose worker model call failed is logged, not spoken, since
it may have been chat. With
`routing.send_or_drop` in `worker.json`, a real request is always answered aloud
([tool-loop.md](tool-loop.md#send-it-or-drop-it-moshi-mode)). Held requests (hand-offs, reminders,
workflows) are read back, and approved as in the LFM3 loop: hold the talk key from
`voice.json` (`alt_r` by default) and say yes before the window closes. Pedro names the key
("Hold the space bar and say yes."). Without a yes in time, Pedro says that nothing was changed. The bridge
needs the `live` extra and macOS Input Monitoring permission for the key. No, silence
or an unclear answer sends no hand-off.

**A read-back has two parts**: the change, and how to answer. You can answer as soon as the change
has been played in full: pressing the talk key stops the second part, and what you say with that same
press counts. If the key goes down earlier and is still down when the change ends, or the change is cut
short, nothing can be approved yet. Pedro then reads it once more, at most once. A no works at any time.

**The space bar as the talk key.** The key is seen in every app, so typing would count. `only_in`
limits it to the app in front when the key goes down, by the name of the app:

```json
"keys": {"push_to_talk": "space", "only_in": ["Ghostty", "python3"]}
```

`python3` is the window of Pedro's face. It works only on macOS and needs no extra permission. It
cannot tell two windows of one app apart: with `Ghostty` in the list, typing in any Ghostty window
counts. A tap shorter than 0.3 s is ignored by the bridge: it starts no phrase and cuts none.

When the result voice plays, the bridge drops Moshi output audio frames while
continuing to forward other frames, except Moshi's text. Dropping parts of an Ogg/Opus stream may
interrupt the client's decoder even after the voice stops; this needs live
verification. The VAD can miss speech or be delayed; on stale input the result
voice waits, and queued speech expires after 30 seconds. If the input audio
queue drops a frame or decoding fails, pause detection stays disabled until a
new Moshi session. A past live bridge run
heard no audio and its cause remains unverified. No live microphone, TTS,
Moshi backend, or remote brain was exercised for this change.

## Offline demo and verification

```sh
uv run python -m pedro_face --fixture src/pedro_face/demo.json
PEDRO_FACE_ASSET_DIR="$HOME/Pictures/pedro-face" \
  uv run python -m pedro_face --fixture src/pedro_face/demo.json
uv run pytest tests/test_pedro_face.py tests/test_face_integration.py
```

The fixture uses synthetic levels only and loops until the window closes. Tests
create tiny synthetic images and audio, never real voice. The package is included
in the wheel via `pyproject.toml`. Tk and a display are needed for the window.

## Audio device selection

In `voice.json`, optional top-level `input_device` and `output_device` select
PortAudio devices by name; omit them to use the defaults. For example:

```json
{"input_device": "MacBook Pro Microphone", "output_device": "MacBook Pro Speakers"}
```

This applies to both voices:

- **LFM3 voice** (`pedro-voice`): uses both names.
- **Moshi mode** (`pedro-bridge --voice-config`): the bridge plays Pedro's results on
  `output_device`. The bridge opens no microphone. `client/moshi_client.py` uses both
  names from the same file.

Startup logs the selected device names and default sample rates; the bridge logs only the
output. The bridge does not start if `output_device` does not exist. Input capture
restarts on an error or missing callbacks, and output controls its own stream.
The 48 kHz duplex-device scenario and the specific AUHAL error still need a
live retest; these changes have only synthetic device tests. LFM3 may
speak sanitized no-tool model answers. Moshi leaves those to its own voice.
