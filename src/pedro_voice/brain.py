"""The brain runs on this Mac by default, and is never a hosted model.

The worker talks to the brain; the voice process only checks, before it
starts, that the worker's configured brain is on this machine (the default:
Qwen on the Mac's own llama-server) or on a private network the owner runs
(a GPU server or cluster, chosen with another worker config). There is no
automatic fallback: an unreachable brain is reported, and nothing is done.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

from pedro_worker.config import WorkerConfig


class BrainError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Brain:
    host: str
    """From config, not a model."""
    model: str

    @property
    def spoken(self) -> str:
        """Logged when the brain does not answer: "this Mac" for loopback."""
        return "this Mac" if _loopback(self.host) else self.host


def _loopback(host: str) -> bool:
    host = host.lower().strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def private_host(host: str) -> bool:
    """Loopback, a private or tailnet (CGNAT) address, a MagicDNS short name, or ``*.ts.net``."""
    host = host.lower().strip("[]")
    if not host:
        return False
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".ts.net", ".local")):
        return True
    return "." not in host  # a single-label MagicDNS name such as pedrogpt


def check_brain(worker: WorkerConfig, *, give_up_s: float) -> Brain:
    """Refuse a hosted brain, and a voice give-up shorter than the worker's own timeout.

    The second rule means the worker always answers (with "the background model
    didn't answer") before the voice gives up, so a late result is never
    something the owner was told did not happen.
    """
    host = urlsplit(worker.model.base_url).hostname or ""
    if not private_host(host):
        raise BrainError(
            f"the worker's brain host {host!r} is not on this machine or the tailnet; "
            "Pedro never uses a hosted model"
        )
    if give_up_s <= worker.model.timeout_s:
        raise BrainError(
            f"timing.give_up_s ({give_up_s:g}) must exceed the worker's model.timeout_s "
            f"({worker.model.timeout_s:g})"
        )
    return Brain(host=host, model=worker.model.model)
