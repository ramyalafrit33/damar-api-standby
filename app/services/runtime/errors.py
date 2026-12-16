"""Decide whether a bot's last words mean "retry will work" or "retrying is pointless".

A rejected token used to restart every few seconds forever, which is a broken button
with extra steps. Only failures that a retry could plausibly fix may loop, and only up
to a ceiling; anything else parks the bot with one line the owner can act on.
"""
from __future__ import annotations

# Each rule: substrings that identify the failure, then the single line the owner sees.
TERMINAL_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "invalidtoken",
            "was rejected by the server",
            "invalid bot token",
            "unauthorized",
            "401: unauthorized",
            "telegram.error.forbidden",
        ),
        "Telegram rejected this bot's token. Create a new one in BotFather and update it here.",
    ),
    (
        ("modulenotfounderror", "importerror: no module named", "no module named"),
        "This bot needs a Python package that is not installed. Add it to requirements.txt, then press restart.",
    ),
    (
        ("syntaxerror", "indentationerror", "taberror"),
        "This bot's code has a syntax error, so it cannot start. Fix the file, then press restart.",
    ),
    (
        ("can't open file", "no such file or directory"),
        "This bot's start file is missing. Upload the bot again.",
    ),
)


def classify(lines: list[str]) -> tuple[bool, str]:
    """(terminal, message) for the output a bot produced before it died."""
    text = "\n".join(lines[-40:]).lower()
    if not text.strip():
        return False, ""
    for hints, message in TERMINAL_RULES:
        if any(hint in text for hint in hints):
            return True, message
    return False, ""
