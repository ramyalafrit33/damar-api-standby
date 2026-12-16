"""Scrub credentials before a bot log line is stored or shown.

A rejected Telegram token was written into bot_logs in full plaintext, and bot_logs is
what the owner's log screen reads. A token in a log is a credential leak, so every path
that keeps a bot log line runs it through redact() first.
"""
from __future__ import annotations

import re

PLACEHOLDER = "[redacted]"

# Telegram bot tokens: the numeric bot id, a colon, then the secret.
_TELEGRAM = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")
# "token": "...", bot_token=..., api_key: ..., password=...
_ASSIGNED = re.compile(
    r"(?i)\b(bot_token|token|api_key|apikey|api_secret|secret|password|passwd|passphrase|authorization)"
    r"(\s*[:=]\s*)(['\"]?)([^\s'\",;]{6,})\3"
)
_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]{12,}")
_SK = re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b")
# postgresql://user:password@host and any other scheme with inline credentials
_URL_CRED = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^:\s/@]+:)([^@\s]+)(@)")


def redact(text: str) -> str:
    """Return text with anything shaped like a credential replaced by a placeholder."""
    if not text:
        return text
    out = _TELEGRAM.sub(PLACEHOLDER, text)
    out = _BEARER.sub(lambda m: m.group(1) + PLACEHOLDER, out)
    out = _SK.sub(PLACEHOLDER, out)
    out = _URL_CRED.sub(lambda m: m.group(1) + PLACEHOLDER + m.group(3), out)
    out = _ASSIGNED.sub(
        lambda m: m.group(1) + m.group(2) + m.group(3) + PLACEHOLDER + m.group(3), out
    )
    return out
