"""Remove secrets from what the conversation log is about to write.

The same rules as Pi's log in the sandbox (``convlog/redact.ts`` in pi-agent-template),
and ``tests/fixtures/redaction-cases.jsonl`` is that file's copy of the shared cases.
Only the secret is replaced; the conversation around it stays.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

MIN_KNOWN = 8
MAX_DEPTH = 64

# ASCII: like JavaScript's, ``\b`` then also finds a token right after an accented letter.
_A = re.ASCII
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("kei_token", re.compile(r"\bkh_(?:live|test)_[A-Za-z0-9_-]{8,}", _A)),
    ("jwt", re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", _A)),
    ("bearer", re.compile(
        r"\b(?P<keep>bearer\s+)[A-Za-z0-9._~+/-]{7,}[A-Za-z0-9_~+/-]=*", _A | re.IGNORECASE)),
    ("api_key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}", _A)),
    ("github_token", re.compile(
        r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})", _A)),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}", _A)),
    ("aws_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", _A)),
    ("google_token", re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}", _A)),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}", _A)),
    ("assignment", re.compile(
        r"\b(?P<keep>(?:password|passwd|secret|client[_-]?secret|api[_-]?key|access[_-]?token"
        r"|refresh[_-]?token)[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,;}]{6,}", _A | re.IGNORECASE)),
)  # fmt: skip
"""Each rule's secret is the whole match, or all of it after the ``keep`` group."""

_SECRET_KEY = re.compile(
    r"(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[_-]?key|apikey|password"
    r"|passwd|secret|client[_-]?secret|access[_-]?token|refresh[_-]?token|token)",
    re.IGNORECASE,
)
"""A field with this name is a secret as a whole."""
_SECRET_VARIABLE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|CREDENTIAL|PRIVATE_KEY", re.IGNORECASE
)


def known_secrets(env: Mapping[str, str]) -> tuple[str, ...]:
    """The values of the variables that are named like a secret."""
    return tuple(v for k, v in env.items() if len(v) >= MIN_KNOWN and _SECRET_VARIABLE.search(k))


def redact_text(text: str, known: Sequence[str] = ()) -> str:
    for value in sorted((k for k in known if len(k) >= MIN_KNOWN), key=len, reverse=True):
        text = text.replace(value, "[REDACTED:known]")
    for name, rule in _RULES:
        keep = r"\g<keep>" if "keep" in rule.groupindex else ""
        text = rule.sub(f"{keep}[REDACTED:{name}]", text)
    return text


def redact(value: Any, known: Sequence[str] = (), depth: int = 0) -> Any:
    """``value`` (JSON data) with every secret in it replaced."""
    if depth > MAX_DEPTH:
        return "[REDACTED:too_deep]"
    if isinstance(value, str):
        return redact_text(value, known)
    if isinstance(value, list):
        return [redact(v, known, depth + 1) for v in value]
    if isinstance(value, dict):
        return {
            k: "[REDACTED:field]"
            if isinstance(v, str) and v and _SECRET_KEY.fullmatch(k)
            else redact(v, known, depth + 1)
            for k, v in value.items()
        }
    return value
