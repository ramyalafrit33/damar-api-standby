"""Static pre-run scan of uploaded bot files.

This is a heuristic gate, not an antivirus: it blocks known miner / reverse-shell
markers and executable payloads, and flags risky patterns for the admin. Docker
isolation, no-root, read-only rootfs, dropped capabilities and resource limits
remain the real containment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from pathlib import Path

from .storage import BLOCKED_EXTENSIONS

MAX_SCAN_BYTES = 2 * 1024 * 1024

BLOCK_PATTERNS: list[tuple[str, str]] = [
    ("stratum+tcp", "mining pool URL"),
    ("stratum+ssl", "mining pool URL"),
    ("stratum+udp", "mining pool URL"),
    ("cryptonight", "cryptominer algorithm"),
    ("randomx", "cryptominer algorithm"),
    ("xmrig", "known cryptominer"),
    ("minerd", "known cryptominer"),
    ("cpuminer", "known cryptominer"),
    ("lolminer", "known cryptominer"),
    ("nicehash", "mining service"),
    ("monero", "cryptocurrency mining reference"),
    ("/bin/sh -i", "reverse shell pattern"),
    ("bash -i >&", "reverse shell pattern"),
    ("socket.socket(socket.AF_INET,socket.SOCK_STREAM)", "possible reverse shell"),
    ("dup2(s.fileno()", "reverse shell pattern"),
    ("base64 -d | sh", "obfuscated shell execution"),
    ("base64 --decode | bash", "obfuscated shell execution"),
    ("curl | bash", "remote shell execution"),
    ("wget -qo- | sh", "remote shell execution"),
    ("/etc/shadow", "system credential file access"),
    ("~/.ssh/id_rsa", "ssh key access"),
    ("/proc/1/root", "container escape attempt"),
    ("docker.sock", "docker socket access"),
    ("rm -rf /", "destructive command"),
]

WARN_PATTERNS: list[tuple[str, str]] = [
    ("subprocess.", "spawns subprocesses"),
    ("os.system(", "runs shell commands"),
    ("eval(", "dynamic code evaluation"),
    ("exec(", "dynamic code execution"),
    ("child_process", "spawns subprocesses"),
    ("requests.post(", "outbound HTTP POST"),
    ("telegram", "telegram client"),
]

MINER_FILENAMES = {"xmrig", "minerd", "cpuminer", "lolminer", "nbminer", "phoenixminer", "ethminer"}


@dataclass
class Finding:
    severity: str  # block | warn
    path: str
    rule: str
    detail: str


def scan_tree(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            stem = path.stem.lower()
            if stem in MINER_FILENAMES:
                findings.append(Finding("block", rel, "miner-binary", "known miner executable name"))
            if path.suffix.lower() in BLOCKED_EXTENSIONS:
                findings.append(Finding("block", rel, "blocked-extension", f"executable payload ({path.suffix})"))
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size > MAX_SCAN_BYTES:
                findings.append(Finding("warn", rel, "large-file", f"{size // 1024} KB file not deep-scanned"))
                continue
            try:
                text = path.read_text(errors="ignore").lower()
            except OSError:
                continue
            for needle, detail in BLOCK_PATTERNS:
                if needle in text:
                    findings.append(Finding("block", rel, "blocked-pattern", detail))
            for needle, detail in WARN_PATTERNS:
                if needle in text:
                    findings.append(Finding("warn", rel, "review-pattern", detail))
    return findings


def is_blocked(findings: list[Finding]) -> bool:
    return any(f.severity == "block" for f in findings)


def as_dicts(findings: list[Finding]) -> list[dict]:
    return [asdict(f) for f in findings]
