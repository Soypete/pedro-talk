"""This Mac's settings, and the config files made from them.

    pedro_setup.py ask                    ask for what is missing, save it, write the files
    pedro_setup.py audio                  choose the microphone and the speaker, and test for echo
    pedro_setup.py write MAIL MODE        write the files
    pedro_setup.py start MAIL MODE        write them, and refuse if Pedro would not run with them
    pedro_setup.py get NAME               print one setting
    pedro_setup.py sandbox MAIL           create the sandbox, or check the one that is there
    pedro_setup.py pi-model glm|qwen      which model Pi uses, set in Kei

MAIL is madeup or gmail. MODE is one-voice or moshi. With DEBUG=1 the conversation is written down.
The settings are in ``$PEDRO_HOME/setup.json``, never in git; ``settings.example.json`` shows them
all. They are names and addresses, not secrets.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ["PEDRO_HOME"])
DEMO = HOME / "demo"
SETTINGS = HOME / "setup.json"
MAILS = ("madeup", "gmail")
MODES = ("one-voice", "moshi")
POLICY = HERE.parent.parent / "agents/assistant/policy/openshell/example.json"
DEFAULTS = {
    "model_url": "http://127.0.0.1:8081",
    "model": "qwen3.8-27b",
    "pi_qwen_url": "",
    "pi_qwen_ip": "",
    "pi_qwen_profile": "",
    "pi_glm_url": "",
    "pi_glm_ip": "",
    "pi_glm_profile": "",
    "kei_workspace": "",
    "pi_agent_id": "",
    "gmail_connector_id": "",
    "service_principal": "sp-pedro-voice",
    "mic": "",
    "speaker": "",
    "talk_key": "space",
    "face_assets": "",
    "image": "localhost/pi-agent-example:demo",
    "sandbox": "pedro-demo",
}
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def load() -> dict[str, str]:
    saved = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    unknown = set(saved) - set(DEFAULTS)
    if unknown:
        sys.exit(f"{SETTINGS}: unknown settings: {', '.join(sorted(unknown))}")
    return {**DEFAULTS, **saved}


def save(path: Path, data: Any) -> None:
    """Whole or not at all, and readable only by the owner."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    new.replace(path)


def fill(node: Any, values: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {k: fill(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [fill(v, values) for v in node]
    if isinstance(node, str):
        return re.sub(r"@([A-Z_]+)@", lambda m: values[m[1]], node)
    return node


def write(mail: str, mode: str) -> None:
    s = load()
    missing = [k for k in ("pi_qwen_url", "pi_qwen_ip", "mic", "speaker") if not s[k]]
    if missing:
        sys.exit(f"not set yet: {', '.join(missing)}. Run: make config")
    values = {k.upper(): v for k, v in s.items()} | {
        "HOME": str(HOME),
        "DEMO": str(DEMO),
        "MODELS": os.environ["PEDRO_MODELS"],
        "LFM_PORT": os.environ["LFM_PORT"],
        "TALK_KEY": os.environ.get("TALK_KEY") or s["talk_key"],
    }

    def made(template: str, mail: str) -> Any:
        return fill(json.loads((HERE / template).read_text()), values | {"MAIL": mail})

    worker = made("worker.template.json", mail)
    worker["routing"]["one_voice"] = mode == "one-voice"
    if os.environ.get("DEBUG") == "1":
        worker["debug"] = {"conversation_log": True}
    else:
        del worker["transcript_log"]  # a conversation is written down only in debug
    save(DEMO / "worker.json", worker)
    save(DEMO / "voice.json", made("voice.template.json", mail))
    for box in MAILS:
        policy(box, s)
        config = made("pi.template.json", box)
        if box == "gmail" and s["gmail_connector_id"]:
            config["agents"]["example"]["gmail_connector_id"] = s["gmail_connector_id"]
        save(DEMO / f"pi-{box}.json", config)


def check() -> None:
    """Say what is wrong before anything starts."""
    from pedro_worker.config import ConfigError, WorkerConfig

    try:
        WorkerConfig.load(DEMO / "worker.json")
    except ConfigError as exc:
        sys.exit(f"{DEMO}/worker.json was refused: {exc}")


def policy(mail: str, s: dict[str, str]) -> None:
    """The assistant's own sandbox policy, with this Mac's model servers."""
    doc = json.loads(POLICY.read_text())
    rules = doc["network_policies"]
    del rules["kei_control_plane"]  # the provider kei-example brings this rule
    if mail == "madeup":
        del rules["tool_inbox_gmail"]  # this sandbox cannot reach Gmail at all
    (model,) = rules["model"]["endpoints"]
    rules["model"]["endpoints"] = [
        model
        | {"host": urlsplit(s[f"pi_{m}_url"]).hostname, "allowed_ips": [s[f"pi_{m}_ip"] + "/32"]}
        for m in ("qwen", "glm")
        if s[f"pi_{m}_url"]
    ]
    doc["filesystem"]["read_only"].append("/var/log")  # as in every policy that Pedro has run with
    path = DEMO / f"pi-{mail}.policy.json"
    # A sandbox is tied to the exact bytes of this file: don't touch it when nothing changed.
    if not path.exists() or json.loads(path.read_text()) != doc:
        save(path, doc)


def pi_model(which: str) -> None:
    s = load()
    profile, agent, workspace = s[f"pi_{which}_profile"], s["pi_agent_id"], s["kei_workspace"]
    if not (profile and agent and workspace):
        sys.exit(f"set pi_{which}_profile, pi_agent_id and kei_workspace in {SETTINGS} first")
    where = ["--workspace", workspace, "--agent", agent]
    kei = ["kei", "model-profiles"]
    done = subprocess.run(  # noqa: S603
        [*kei, "set-agent-default", profile, *where], stdout=subprocess.DEVNULL, check=False
    )
    if done.returncode:
        sys.exit("Kei did not change the model. Are you logged in? Run: kei login")
    shown = subprocess.run(  # noqa: S603
        [*kei, "assignment", *where], stdout=subprocess.PIPE, check=False
    )
    try:
        assigned = json.loads(shown.stdout)["model_profile_assignments"]
        (now,) = [a["display_name"] for a in assigned if a["is_default"]]
    except (ValueError, KeyError):
        sys.exit("Kei took the change, but does not say which model Pi uses now. Run it again.")
    print(f"Pi now uses: {now}")
    if now != profile:
        sys.exit(f"that is not {profile}")


def sandbox(mail: str) -> None:
    from pedro_agents.openshell import (
        OpenShellDriver,
        SandboxFailure,
        sdk_client_factory,
        sdk_spec,
    )
    from pedro_agents.openshell_config import OpenShellConfigError, load_openshell_config

    try:
        config = load_openshell_config(DEMO / f"pi-{mail}.json", ("example",))
        name = config.agents["example"].sandbox
        driver = OpenShellDriver(config, client_factory=sdk_client_factory, spec_factory=sdk_spec)
        driver.prepare("example")
    except OpenShellConfigError as exc:
        sys.exit(f"{DEMO}/pi-{mail}.json was refused: {exc}")
    except SandboxFailure as exc:
        help_ = {
            "sandbox_config_changed": "It was made from another image or policy. Delete it and run "
            f"make pi again: XDG_CONFIG_HOME=~/.config openshell sandbox delete {name}",
            "sandbox_not_owned": "A sandbox with this name is there, and Pedro did not make it.",
            "sandbox_create_failed": "Are the providers there? See: make check",
            "gateway_unavailable": "Is the gateway running? See: make check",
        }
        sys.exit(f"sandbox {name}: {exc}. {help_.get(str(exc), '')}".rstrip())
    print(f"sandbox {name}: ready")


# --- asking ---


def ask(label: str, current: str, *, optional: bool = False) -> str:
    hint = f" [{current}]" if current else (" [none]" if optional else "")
    while True:
        answer = input(f"{label}{hint}: ").strip() or current
        if answer or optional:
            return "" if answer == "none" else answer


def choose(kind: str, names: list[str], current: str) -> str:
    """A device by name: its number changes when something is plugged in."""
    if not names:
        sys.exit(f"this Mac has no {kind}")
    print(f"\n{kind}:")
    for i, name in enumerate(names, 1):
        print(f"  {i}. {name}{'  (now)' if name == current else ''}")
    while True:
        answer = input(f"Number{' [keep]' if current in names else ''}: ").strip()
        if not answer and current in names:
            return current
        if answer.isdecimal() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1]


def devices() -> tuple[list[str], list[str]]:
    import sounddevice as sd

    found = list(sd.query_devices())
    return (
        list(dict.fromkeys(d["name"] for d in found if d["max_input_channels"] > 0)),
        list(dict.fromkeys(d["name"] for d in found if d["max_output_channels"] > 0)),
    )


def address(url: str) -> str:
    """The sandbox may reach only this one address, so the policy has to name it."""
    try:
        found = socket.getaddrinfo(urlsplit(url).hostname, 443, socket.AF_INET)
    except OSError:
        return ""
    return str(found[0][4][0])


RATE = 48_000
TONE_HZ = 1000
ECHO_DB = 12.0
"""The tone must stand out this far above the room to count as echo."""


def rise_db(quiet: Any, during: Any) -> float:
    """How far the tone stands out, against nearby frequencies and against before it played."""
    import numpy as np

    def power(x: Any, hz: int) -> float:
        wave = np.exp(-2j * np.pi * hz * np.arange(len(x)) / RATE)
        return float(abs(np.mean(x * np.hanning(len(x)) * wave)) ** 2)

    near = [TONE_HZ + step for step in range(-200, 201, 10) if abs(step) >= 30]
    room = max(float(np.mean([power(x, hz) for hz in near])) for x in (quiet, during))
    room = max(room, power(quiet, TONE_HZ))  # a hum that was already there is not echo
    return float(10 * np.log10((power(during, TONE_HZ) + 1e-18) / (room + 1e-18)))


def echo(mic: str, speaker: str) -> float | None:
    """Listen while a short tone plays. Nothing is saved. ``None``: the mic sent only silence."""
    import time

    import numpy as np
    import sounddevice as sd

    blocks: list[Any] = []
    tone = 0.15 * np.sin(2 * np.pi * TONE_HZ * np.arange(int(RATE * 1.5)) / RATE)
    with sd.InputStream(
        device=sd.query_devices(mic, "input")["index"],
        samplerate=RATE,
        channels=1,
        callback=lambda data, *_: blocks.append(data[:, 0].copy()),
    ):
        time.sleep(1.3)
        start = sum(map(len, blocks))
        out = sd.query_devices(speaker, "output")["index"]
        sd.play(tone.astype("float32"), RATE, device=out, blocking=True)
        time.sleep(0.2)
    heard = np.concatenate(blocks)
    if not np.any(heard):
        return None
    half = RATE // 2
    return rise_db(heard[start - half : start], heard[start + half : start + 2 * half])


def audio() -> None:
    if not sys.stdin.isatty():
        sys.exit("make audio asks questions: run it in your own terminal")
    s = load()
    mics, speakers = devices()
    mic = choose("Microphone", mics, s["mic"])
    speaker = choose("Speaker or headphones", speakers, s["speaker"])
    input("\nPress Enter, then stay quiet for 3 seconds. You will hear a short tone. ")
    db = echo(mic, speaker)
    if db is None:
        print("The microphone sent only silence. Is it muted, or not allowed for this terminal?")
    elif db >= ECHO_DB:
        print(f"ECHO: the microphone heard the tone ({db:.0f} dB above the room). Use headphones.")
    else:
        print("No echo. (Did you hear the tone? If not, choose another speaker.)")
    if input("Use these two for Pedro? [y/N] ").strip().lower() != "y":
        print("Nothing changed.")
        return
    save(SETTINGS, s | {"mic": mic, "speaker": speaker})
    print(f"Saved. microphone: {mic}   speaker: {speaker}")


def ask_model(s: dict[str, str], which: str, label: str, *, optional: bool) -> None:
    url_key, ip_key = f"pi_{which}_url", f"pi_{which}_ip"
    while True:
        s[url_key] = ask(
            f"{label} for Pi, an https address that ends in /v1", s[url_key], optional=optional
        )
        url = urlsplit(s[url_key])
        if not s[url_key]:
            s[ip_key] = ""
            return
        if url.scheme == "https" and url.hostname and url.path == "/v1" and url.port in (None, 443):
            break
        print("It must look like https://HOST/v1")
        s[url_key] = ""
    while True:
        s[ip_key] = ask("  its IP address", address(s[url_key]) or s[ip_key])
        try:
            ipaddress.IPv4Address(s[ip_key])
            break
        except ValueError:
            print("That is not an IPv4 address.")
            s[ip_key] = ""
    s[f"pi_{which}_profile"] = ask(
        "  its model profile in Kei (kei model-profiles list), for make pi-model",
        s[f"pi_{which}_profile"],
        optional=True,
    )


def ask_id(s: dict[str, str], key: str, label: str) -> None:
    while True:
        s[key] = ask(label, s[key], optional=True)
        if not s[key] or UUID.fullmatch(s[key]):
            return
        print("That is not an id. It has 36 characters. Type none to leave it out.")
        s[key] = ""


def ask_all() -> None:
    if not sys.stdin.isatty():
        sys.exit("make config asks questions: run it in your own terminal")
    s = load()
    print("Enter keeps what is in [brackets]. Nothing here is a secret: never type a key or token.")
    print("The model servers are explained in docs/setup.md.")
    s["model_url"] = ask("Model server for Pedro, without /v1", s["model_url"]).rstrip("/")
    s["model"] = ask("  its model", s["model"])
    ask_model(s, "qwen", "Model server", optional=False)
    ask_model(s, "glm", "Second model server", optional=True)
    s["kei_workspace"] = ask("Kei workspace", s["kei_workspace"], optional=True)
    ask_id(s, "pi_agent_id", "Pi's agent id in Kei (kei bot agents list), for make pi-model")
    ask_id(s, "gmail_connector_id", "Gmail connector id (kei connectors list), for make demo-gmail")
    mics, speakers = devices()
    s["mic"] = choose("Microphone", mics, s["mic"])
    s["speaker"] = choose("Speaker or headphones", speakers, s["speaker"])
    s["face_assets"] = ask("Folder with Pedro's pictures", s["face_assets"], optional=True)
    save(SETTINGS, s)
    write("madeup", "one-voice")
    print(f"\nsaved: {SETTINGS}\nwritten: {DEMO}")


def main(args: list[str]) -> None:
    match args:
        case ["ask"]:
            ask_all()
        case ["write", mail, mode] if mail in MAILS and mode in MODES:
            write(mail, mode)
        case ["start", mail, mode] if mail in MAILS and mode in MODES:
            write(mail, mode)
            check()
        case ["audio"]:
            audio()
        case ["get", name] if name in DEFAULTS:
            print(load()[name])
        case ["sandbox", mail] if mail in MAILS:
            sandbox(mail)
        case ["pi-model", ("glm" | "qwen") as which]:
            pi_model(which)
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
